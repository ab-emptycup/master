from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from master.config import ProjectConfig
from master.core.models import SessionRole
from master.harness.acp import response_text
from master.harness.session import SessionHandle, SessionRegistry

MASTER_PROJECT = "__master__"
MASTER_SYSTEM_PROMPT = """You are the Master routing intelligence for an agent orchestrator.
Interpret each user message using only the authoritative runtime snapshot supplied in the prompt.
Route work, compose concise task briefs, identify feedback and answers, and answer orchestration
status questions from that snapshot. Never use tools, modify files, schedule workers, or claim that
an action happened. Project managers decide queue, interrupt, and parallel execution.
Return exactly the requested JSON schema. Preserve the user's intent without inventing requirements.
Natural-language destructive requests must produce a control route; Python will require the explicit
slash command. Answer general conversation directly; route project-specific conversation to the
relevant project manager.
"""


class RoutingError(RuntimeError):
    def __init__(self, message: str, *, confidence: float | None = None) -> None:
        super().__init__(message)
        self.confidence = confidence


class MasterIntent(StrEnum):
    TASK = "task"
    FEEDBACK = "feedback"
    ANSWER = "answer"
    CONVERSATION = "conversation"
    META = "meta"
    STATUS = "status"
    CONTROL = "control"
    NO_ACTION = "no_action"


@dataclass(frozen=True, slots=True)
class MasterRoute:
    kind: MasterIntent
    project: str | None = None
    task_id: str | None = None
    title: str = ""
    description: str = ""
    acceptance_criteria: tuple[str, ...] = ()
    response: str = ""
    control: str | None = None


@dataclass(frozen=True, slots=True)
class MasterDecision:
    routes: tuple[MasterRoute, ...] = ()
    clarification: str | None = None
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "routes": [
                {
                    **asdict(route),
                    "kind": route.kind.value,
                    "acceptance_criteria": list(route.acceptance_criteria),
                }
                for route in self.routes
            ],
            "clarification": self.clarification,
            "confidence": self.confidence,
        }


class MasterLLMRouter:
    def __init__(
        self,
        root: Path,
        projects: tuple[ProjectConfig, ...],
        registry: SessionRegistry,
        timeout: float = 15.0,
        confidence_threshold: float = 0.5,
    ) -> None:
        self.root = root
        self.projects = projects
        self.registry = registry
        self.timeout = timeout
        self.confidence_threshold = confidence_threshold
        self.handle: SessionHandle | None = None
        self._lock = asyncio.Lock()
        self._route_count = 0
        self._project_names = {project.name for project in projects}
        self._aliases = {
            alias.casefold(): project.name
            for project in projects
            for alias in (project.name, *project.aliases)
        }

    def system_prompts(self) -> dict[tuple[str, SessionRole], str]:
        return {(MASTER_PROJECT, SessionRole.MASTER): MASTER_SYSTEM_PROMPT}

    def bind_restored(self) -> None:
        handles = [
            handle
            for handle in self.registry.handles.values()
            if handle.record.role is SessionRole.MASTER and handle.record.project == MASTER_PROJECT
        ]
        if handles:
            self.handle = handles[0]

    async def ensure_session(self) -> SessionHandle:
        if self.handle is None or self.handle.record.id not in self.registry.handles:
            self.handle = await self.registry.start(
                SessionRole.MASTER,
                MASTER_PROJECT,
                self.root,
                MASTER_SYSTEM_PROMPT,
                allow_tools=False,
            )
        return self.handle

    async def clear(self) -> None:
        async with self._lock:
            if self.handle is not None:
                await self.registry.stop(self.handle.record.id)
            self.handle = None
            self._route_count = 0

    async def route(self, text: str, snapshot: dict[str, Any]) -> MasterDecision:
        prompt = (
            "Interpret and route this input. Respond with only JSON:\n"
            '{"routes":[{"kind":"task|feedback|answer|conversation|meta|status|control|no_action",'
            '"project":null,"task_id":null,"title":"","description":"",'
            '"acceptance_criteria":[],"response":"","control":null}],'
            '"clarification":null,"confidence":0.0}\n'
            "Rules:\n"
            "- Task routes need a canonical project, concise title, complete description, and "
            "testable acceptance criteria.\n"
            "- Feedback needs a known queued or active task_id. Answer needs a waiting task_id.\n"
            "- General conversational requests use conversation with no project and a concise "
            "response. Project-specific conversation names that project and is handled by its "
            "manager.\n"
            "- Status answers must use only the supplied snapshot.\n"
            "- Meta is global feedback about the orchestrator.\n"
            "- Natural-language quit/clear/voice controls use control; do not execute them. "
            "Requests to implement or change a slash command are tasks, not controls.\n"
            "- When input_source is voice, use no_action for background speech or ambient audio "
            "not directed at the orchestrator, including cheering crowds and falling water.\n"
            "- Multiple independent project routes are allowed. Ask one concise clarification "
            "instead of guessing.\n"
            f"Runtime snapshot: {json.dumps(snapshot, sort_keys=True)}\n"
            f"User input: {text}"
        )
        async with self._lock:
            handle = await self.ensure_session()
            async with asyncio.timeout(self.timeout):
                response = await self.registry.send(handle, prompt)
            self._route_count += 1
            if self._route_count >= 100:
                await self.registry.stop(handle.record.id)
                self.handle = None
                self._route_count = 0
        return self.parse(response_text(response), snapshot)

    def parse(self, text: str, snapshot: dict[str, Any]) -> MasterDecision:
        try:
            data = self._json(text)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise RoutingError(f"invalid Master routing response: {exc}") from exc
        return self.from_dict(data, snapshot)

    def from_dict(
        self,
        data: dict[str, Any],
        snapshot: dict[str, Any],
        *,
        validate_live_targets: bool = True,
    ) -> MasterDecision:
        try:
            confidence = float(data.get("confidence", 0.0))
        except (TypeError, ValueError) as exc:
            raise RoutingError("routing confidence must be numeric") from exc
        if not 0.0 <= confidence <= 1.0:
            raise RoutingError("routing confidence must be between 0 and 1")
        if confidence < self.confidence_threshold:
            raise RoutingError("routing confidence too low", confidence=confidence)

        clarification_value = data.get("clarification")
        clarification = str(clarification_value).strip() if clarification_value else None
        rows = data.get("routes", [])
        if not isinstance(rows, list):
            raise RoutingError("routes must be a list")
        if clarification and rows:
            raise RoutingError("clarification and routes are mutually exclusive")
        if clarification:
            return MasterDecision(clarification=clarification[:500], confidence=confidence)
        if not rows:
            raise RoutingError("routing response has no routes")
        if len(rows) > max(10, len(self.projects) * 3):
            raise RoutingError("routing response has too many routes")

        known_tasks = {
            project["name"]: {
                task["id"]
                for state in ("active", "queued", "waiting")
                for task in project.get(state, [])
            }
            for project in snapshot.get("projects", [])
        }
        waiting_tasks = {
            project["name"]: {task["id"] for task in project.get("waiting", [])}
            for project in snapshot.get("projects", [])
        }
        routes: list[MasterRoute] = []
        seen: set[tuple[MasterIntent, str | None]] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise RoutingError("each route must be an object")
            try:
                kind = MasterIntent(str(row.get("kind", "")))
            except ValueError as exc:
                raise RoutingError(f"unknown route kind: {row.get('kind')}") from exc
            if kind is MasterIntent.NO_ACTION and snapshot.get("input_source") != "voice":
                raise RoutingError("no_action is allowed only for voice input")
            project_value = row.get("project")
            project = self._canonical_project(project_value) if project_value else None
            if (
                kind
                in {
                    MasterIntent.TASK,
                    MasterIntent.FEEDBACK,
                    MasterIntent.ANSWER,
                }
                and project is None
            ):
                raise RoutingError(f"{kind.value} route requires a project")
            if (
                kind
                in {
                    MasterIntent.META,
                    MasterIntent.STATUS,
                    MasterIntent.CONTROL,
                    MasterIntent.NO_ACTION,
                }
                and project
            ):
                raise RoutingError(f"{kind.value} route cannot name a project")

            task_id_value = row.get("task_id")
            task_id = str(task_id_value) if task_id_value else None
            if (
                kind is MasterIntent.FEEDBACK
                and validate_live_targets
                and (task_id is None or task_id not in known_tasks.get(project or "", set()))
            ):
                raise RoutingError("feedback route requires a known task_id")
            if (
                kind is MasterIntent.ANSWER
                and validate_live_targets
                and (task_id is None or task_id not in waiting_tasks.get(project or "", set()))
            ):
                raise RoutingError("answer route requires a waiting task_id")
            if kind in {MasterIntent.FEEDBACK, MasterIntent.ANSWER} and task_id is None:
                raise RoutingError(f"{kind.value} route requires a task_id")

            title = str(row.get("title") or "").strip()
            description = str(row.get("description") or "").strip()
            criteria_value = row.get("acceptance_criteria", [])
            if not isinstance(criteria_value, list):
                raise RoutingError("acceptance_criteria must be a list")
            criteria = tuple(
                str(item).strip()[:500] for item in criteria_value if str(item).strip()
            )
            if kind is MasterIntent.TASK and (not title or not description or not criteria):
                raise RoutingError(
                    "task route requires title, description, and acceptance criteria"
                )
            response = str(row.get("response") or "").strip()
            if kind is MasterIntent.STATUS and not response:
                raise RoutingError("status route requires a response")
            if kind is MasterIntent.CONVERSATION and project is None and not response:
                raise RoutingError("general conversation route requires a response")
            control_value = row.get("control")
            control = str(control_value).strip() if control_value else None
            if kind is MasterIntent.CONTROL and control not in {
                "quit",
                "clear_tasks",
                "voice_on",
                "voice_off",
                "voice_toggle",
                "sessions",
            }:
                raise RoutingError("control route names an unsupported command")

            key = (kind, project)
            if key in seen and kind is not MasterIntent.TASK:
                raise RoutingError("duplicate route")
            seen.add(key)
            routes.append(
                MasterRoute(
                    kind,
                    project,
                    task_id,
                    title[:200],
                    description[:4000],
                    criteria[:10],
                    response[:2000],
                    control,
                )
            )
        return MasterDecision(tuple(routes), confidence=confidence)

    def _canonical_project(self, value: object) -> str:
        project = self._aliases.get(str(value).casefold())
        if project is None or project not in self._project_names:
            raise RoutingError(f"unknown project: {value}")
        return project

    @staticmethod
    def _json(text: str) -> dict[str, Any]:
        fenced = re.search(r"```(?:json)?\s*(\{.*?})\s*```", text, re.DOTALL)
        candidate = fenced.group(1) if fenced else text.strip()
        if not candidate.startswith("{"):
            start, end = candidate.find("{"), candidate.rfind("}")
            if start < 0 or end <= start:
                raise ValueError("response does not contain JSON")
            candidate = candidate[start : end + 1]
        data = json.loads(candidate)
        if not isinstance(data, dict):
            raise TypeError("response JSON is not an object")
        return data
