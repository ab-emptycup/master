from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from master.config import MASTER_COMPACTION_CONFIG, ProjectConfig
from master.core.models import SessionRole
from master.harness.acp import response_text
from master.harness.session import PermissionPolicy, SessionHandle, SessionRegistry

MASTER_PROJECT = "__master__"
MASTER_PROMPT_VERSION = 2
MASTER_TOOL_POLICY_VERSION = 2
MASTER_SYSTEM_PROMPT = """You are the Master intelligence for an agent orchestrator.
Use the authoritative runtime snapshot and read/search tools when useful. Tools are read-only and
restricted to configured project/data roots. Never modify files, schedule workers, or claim an
action happened. Return one complete decision matching the supplied JSON schema. Use top-level
answer for orchestration, status, and general questions. Use project_message only for reasoning a
project manager should handle. Preserve user intent without inventing requirements. Natural-language
destructive requests become control routes and require Python confirmation. Treat requests to add or
configure managed projects, including master.toml, as task routes for the master project.
"""


class RoutingErrorKind(StrEnum):
    LOW_CONFIDENCE = "low_confidence"
    INVALID_OUTPUT = "invalid_output"
    UNKNOWN_PROJECT = "unknown_project"
    STALE_TARGET = "stale_target"
    AMBIGUOUS_INPUT = "ambiguous_input"
    ROUTER_UNAVAILABLE = "router_unavailable"


class RoutingError(RuntimeError):
    def __init__(
        self,
        diagnostic: str,
        *,
        kind: RoutingErrorKind = RoutingErrorKind.INVALID_OUTPUT,
        user_message: str | None = None,
        confidence: float | None = None,
        repairable: bool = True,
        repair_attempt: int = 0,
    ) -> None:
        super().__init__(diagnostic)
        self.kind = kind
        self.diagnostic = diagnostic
        self.user_message = user_message
        self.confidence = confidence
        self.repairable = repairable
        self.repair_attempt = repair_attempt


class MasterIntent(StrEnum):
    TASK = "task"
    FEEDBACK = "feedback"
    PENDING_INPUT_ANSWER = "pending_input_answer"
    PROJECT_MESSAGE = "project_message"
    META = "meta"
    CONTROL = "control"
    NO_ACTION = "no_action"


@dataclass(frozen=True, slots=True)
class MasterRoute:
    kind: MasterIntent
    project: str | None = None
    task_id: str | None = None
    pending_id: str | None = None
    title: str = ""
    description: str = ""
    acceptance_criteria: tuple[str, ...] = ()
    message: str = ""
    control: str | None = None


@dataclass(frozen=True, slots=True)
class MasterClarification:
    question: str
    candidate_projects: tuple[str, ...] = ()
    candidate_task_ids: tuple[str, ...] = ()
    candidate_pending_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MasterDecision:
    routes: tuple[MasterRoute, ...] = ()
    answer: str | None = None
    clarification: MasterClarification | None = None
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "answer": self.answer,
            "routes": [
                {
                    **asdict(route),
                    "kind": route.kind.value,
                    "acceptance_criteria": list(route.acceptance_criteria),
                }
                for route in self.routes
            ],
            "clarification": asdict(self.clarification) if self.clarification else None,
            "confidence": self.confidence,
        }


NULLABLE_STRING: dict[str, Any] = {"type": ["string", "null"]}
MASTER_DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["schema_version", "answer", "routes", "clarification", "confidence"],
    "properties": {
        "schema_version": {"type": "integer", "const": 1},
        "answer": {**NULLABLE_STRING, "maxLength": 4000},
        "routes": {
            "type": "array",
            "maxItems": 30,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "kind",
                    "project",
                    "task_id",
                    "pending_id",
                    "title",
                    "description",
                    "acceptance_criteria",
                    "message",
                    "control",
                ],
                "properties": {
                    "kind": {"type": "string", "enum": [item.value for item in MasterIntent]},
                    "project": NULLABLE_STRING,
                    "task_id": NULLABLE_STRING,
                    "pending_id": NULLABLE_STRING,
                    "title": {"type": "string", "maxLength": 200},
                    "description": {"type": "string", "maxLength": 4000},
                    "acceptance_criteria": {
                        "type": "array",
                        "maxItems": 10,
                        "items": {"type": "string", "maxLength": 500},
                    },
                    "message": {"type": "string", "maxLength": 4000},
                    "control": {
                        "type": ["string", "null"],
                        "enum": [
                            "quit",
                            "clear_tasks",
                            "voice_on",
                            "voice_off",
                            "voice_toggle",
                            None,
                        ],
                    },
                },
            },
        },
        "clarification": {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "question",
                        "candidate_projects",
                        "candidate_task_ids",
                        "candidate_pending_ids",
                    ],
                    "properties": {
                        "question": {"type": "string", "maxLength": 500},
                        "candidate_projects": {"type": "array", "items": {"type": "string"}},
                        "candidate_task_ids": {"type": "array", "items": {"type": "string"}},
                        "candidate_pending_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                },
            ]
        },
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
}


def master_tool_policy(roots: tuple[Path, ...]) -> PermissionPolicy:
    resolved = tuple(dict.fromkeys(path.expanduser().resolve() for path in roots))
    paths: dict[str, str] = {"*": "deny"}
    external: dict[str, str] = {"*": "deny"}
    for root in resolved:
        paths[str(root)] = "allow"
        paths[f"{root}/**"] = "allow"
        external[str(root)] = "allow"
        external[f"{root}/**"] = "allow"
    for pattern in (
        "*.env",
        "*.env.*",
        "**/.env",
        "**/.env.*",
        "**/.ssh/**",
        "**/.aws/**",
        "**/*credential*",
        "**/*secret*",
        "**/*token*",
    ):
        paths[pattern] = "deny"
    return {
        "*": "deny",
        "read": dict(paths),
        "glob": dict(paths),
        "grep": dict(paths),
        "external_directory": external,
    }


class MasterLLMRouter:
    def __init__(
        self,
        root: Path,
        projects: tuple[ProjectConfig, ...],
        registry: SessionRegistry,
        timeout: float = 15.0,
        confidence_threshold: float = 0.5,
        data_dir: Path | None = None,
        model: str | None = None,
        recent_stream: Callable[[], list[str]] | None = None,
    ) -> None:
        self.root = root.resolve()
        self.data_dir = (data_dir or root / "data").resolve()
        self.projects = projects
        self.registry = registry
        self.timeout = timeout
        self.confidence_threshold = confidence_threshold
        self.model = model
        self._recent_stream = recent_stream or (lambda: [])
        self.handle: SessionHandle | None = None
        self._lock = asyncio.Lock()
        self._project_names = {project.name for project in projects}
        self._aliases = {
            alias.casefold(): project.name
            for project in projects
            for alias in (project.name, *project.aliases)
        }

    def system_prompts(self) -> dict[tuple[str, SessionRole], str]:
        return {(MASTER_PROJECT, SessionRole.MASTER): MASTER_SYSTEM_PROMPT}

    async def bind_restored(self) -> None:
        for handle in list(self.registry.handles.values()):
            if (
                handle.record.role is SessionRole.MASTER
                and handle.record.project == MASTER_PROJECT
            ):
                if (
                    handle.record.system_prompt_version != MASTER_PROMPT_VERSION
                    or handle.record.tool_policy_version != MASTER_TOOL_POLICY_VERSION
                ):
                    await self.registry.stop(handle.record.id)
                    continue
                self.handle = handle
                break

    async def _ensure_process(self) -> SessionHandle:
        if self.handle is None or self.handle.record.id not in self.registry.handles:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            roots = tuple(project.path for project in self.projects) + (self.data_dir,)
            self.handle = await self.registry.start(
                SessionRole.MASTER,
                MASTER_PROJECT,
                self.data_dir,
                MASTER_SYSTEM_PROMPT,
                permission_policy=master_tool_policy(roots),
                process_config={
                    "compaction": dict(MASTER_COMPACTION_CONFIG),
                },
                system_prompt_version=MASTER_PROMPT_VERSION,
                tool_policy_version=MASTER_TOOL_POLICY_VERSION,
            )
        return self.handle

    async def ensure_session(self) -> SessionHandle:
        return await self._ensure_process()

    async def clear(self) -> None:
        async with self._lock:
            if self.handle is not None:
                await self.registry.stop(self.handle.record.id)
            self.handle = None

    async def route(
        self,
        text: str,
        snapshot: dict[str, Any],
        *,
        input_id: str | None = None,
        input_source: str | None = None,
        refresh_snapshot: Any = None,
    ) -> MasterDecision:
        request_id = input_id or uuid4().hex
        source = input_source or str(snapshot.get("input_source", "typed"))
        async with self._lock:
            handle = await self.ensure_session()
            try:
                decision = await self._request_decision(
                    handle, text, request_id, source, snapshot
                )
            except RoutingError as exc:
                if not exc.repairable:
                    raise
                current = refresh_snapshot() if refresh_snapshot is not None else snapshot
                try:
                    return await self._request_decision(
                        handle,
                        text,
                        request_id,
                        source,
                        current,
                        repair=exc,
                    )
                except RoutingError as repaired:
                    repaired.repair_attempt = 1
                    raise
            return decision

    async def _request_decision(
        self,
        handle: SessionHandle,
        text: str,
        input_id: str,
        source: str,
        snapshot: dict[str, Any],
        repair: RoutingError | None = None,
    ) -> MasterDecision:
        pruned = self._prune_snapshot(snapshot)
        payload: dict[str, Any] = {
            "schema_version": 1,
            "input": {"id": input_id, "source": source, "text": text},
            "authoritative_snapshot": pruned,
            "recent_stream": self._recent_stream(),
            "compatible_pending_candidates": [
                pending
                for pending in pruned.get("pending_inputs", [])
                if self._is_compatible_pending(pending)
            ],
        }
        if repair is not None:
            payload["repair"] = {
                "instruction": "Return a complete replacement decision, not a patch.",
                "validation_error": repair.diagnostic,
                "valid_candidates": self._candidates(pruned),
            }
        prompt = (
            "Respond with only JSON matching this schema:\n"
            f"{json.dumps(MASTER_DECISION_SCHEMA, separators=(',', ':'))}\n\n"
            "Rules:\n"
            "- no_action is ONLY for voice input with ambient noise. "
            "Never use no_action for typed or inbox input.\n"
            "- For questions, use answer field with confidence >= 0.9.\n"
            "- For task requests, use a task route with project, title, description, "
            "and acceptance_criteria.\n"
            "- When input includes a Pending request and Pending question, resolve the original "
            "request directly. Never use pending_input_answer for a route_clarification.\n\n"
            f"{json.dumps(payload, sort_keys=True)}"
        )
        temp_session = await handle.client.create_session(f"route-{input_id or 'adhoc'}")
        temp_session_id = str(temp_session["id"])
        try:
            async with asyncio.timeout(self.timeout):
                response = await handle.client.prompt(
                    temp_session_id,
                    prompt,
                    system=handle.system_prompt,
                    model=self.model,
                )
        finally:
            with suppress(Exception):
                await handle.client.delete_session(temp_session_id)
        text = response_text(response)
        try:
            data = self._extract_json(text)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise RoutingError(
                f"invalid routing response: {exc}",
                kind=RoutingErrorKind.INVALID_OUTPUT,
                repairable=True,
            ) from exc
        return self.from_dict(data, snapshot)

    @staticmethod
    def _extract_json(text: str) -> dict[str, Any]:
        import re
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

    @staticmethod
    def _prune_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
        pruned = dict(snapshot)
        projects = []
        for project in pruned.get("projects", []):
            p = dict(project)
            workers = [
                w for w in p.get("workers", [])
                if w.get("session_status") not in {"unavailable", None}
                or w.get("artifact_status") not in {"retained", "cleaned", "lost", None}
            ]
            p["workers"] = workers
            tasks = p.get("tasks", {})
            if isinstance(tasks, dict):
                tasks = dict(tasks)
                tasks["completed"] = tasks.get("completed", [])[:3]
                tasks["failed_cancelled"] = tasks.get("failed_cancelled", [])[:3]
                p["tasks"] = tasks
            projects.append(p)
        pruned["projects"] = projects
        events = [
            e for e in pruned.get("recent_events", [])
            if e.get("category") not in {"failure", "internal_diagnostic"}
        ]
        pruned["recent_events"] = events[:15]
        pruned.pop("truncation", None)
        pruned.pop("extensions", None)
        return pruned

    def from_dict(
        self,
        data: dict[str, Any],
        snapshot: dict[str, Any],
        *,
        validate_live_targets: bool = True,
    ) -> MasterDecision:
        if data.get("schema_version") != 1:
            raise RoutingError("schema_version must be 1")
        try:
            confidence = float(data["confidence"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RoutingError("confidence must be numeric") from exc
        if not 0 <= confidence <= 1:
            raise RoutingError("confidence must be between 0 and 1")

        answer_value = data.get("answer")
        if answer_value is not None and not isinstance(answer_value, str):
            raise RoutingError("answer must be a string or null")
        answer = answer_value.strip() if isinstance(answer_value, str) else None
        if answer_value is not None and not answer:
            raise RoutingError("answer text cannot be empty")
        if answer and len(answer) > 4000:
            raise RoutingError("answer exceeds 4000 characters")

        rows = data.get("routes")
        if not isinstance(rows, list):
            raise RoutingError("routes must be a list")
        if len(rows) > max(10, len(self.projects) * 3):
            raise RoutingError("routing response has too many routes", repairable=False)

        clarification = self._clarification(data.get("clarification"), snapshot)
        if clarification and (answer or rows):
            raise RoutingError("clarification is mutually exclusive with answer and routes")
        if clarification:
            return MasterDecision(clarification=clarification, confidence=confidence)
        if confidence < self.confidence_threshold:
            raise RoutingError(
                "decision confidence is below the action threshold and lacks a clarification",
                kind=RoutingErrorKind.LOW_CONFIDENCE,
                user_message="Master needs a more specific question before taking action.",
                confidence=confidence,
            )
        if not answer and not rows:
            raise RoutingError("decision must contain an answer, routes, or clarification")

        known_tasks = {
            project["name"]: {
                str(task["id"])
                for task in self._project_tasks(
                    project, ("active", "queued", "waiting", "held")
                )
            }
            for project in snapshot.get("projects", [])
        }
        pending_ids = {
            str(pending["id"])
            for pending in snapshot.get("pending_inputs", [])
            if self._is_compatible_pending(pending)
        }
        routes: list[MasterRoute] = []
        seen: set[tuple[MasterIntent, str | None, str | None]] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise RoutingError("each route must be an object")
            try:
                kind = MasterIntent(str(row.get("kind", "")))
            except ValueError as exc:
                raise RoutingError(f"unknown route kind: {row.get('kind')}") from exc
            project_value = row.get("project")
            project = self._canonical_project(project_value) if project_value else None
            if kind in {MasterIntent.TASK, MasterIntent.FEEDBACK, MasterIntent.PROJECT_MESSAGE}:
                if project is None:
                    raise RoutingError(f"{kind.value} route requires a project")
            elif project is not None:
                raise RoutingError(f"{kind.value} route cannot name a project")

            task_id = self._optional_string(row.get("task_id"))
            pending_id = self._optional_string(row.get("pending_id"))
            title = self._bounded_string(row.get("title"), "title", 200)
            description = self._bounded_string(row.get("description"), "description", 4000)
            message = self._bounded_string(row.get("message"), "message", 4000)
            criteria_value = row.get("acceptance_criteria", [])
            if not isinstance(criteria_value, list):
                raise RoutingError("acceptance_criteria must be a list")
            criteria = tuple(
                self._bounded_string(value, "acceptance criterion", 500)
                for value in criteria_value
            )
            if len(criteria) > 10:
                raise RoutingError("task route has more than 10 acceptance criteria")

            if kind is MasterIntent.TASK and (not title or not description or not criteria):
                raise RoutingError(
                    "task route requires title, description, and acceptance criteria"
                )
            if kind is MasterIntent.FEEDBACK:
                if not task_id:
                    raise RoutingError("feedback route requires a task_id")
                if validate_live_targets and task_id not in known_tasks.get(project or "", set()):
                    raise RoutingError(
                        f"feedback target {task_id} is not currently active or queued",
                        kind=RoutingErrorKind.STALE_TARGET,
                        user_message="That task is no longer active. Should this be a new task?",
                    )
                if not message:
                    raise RoutingError("feedback route requires a message")
            if kind is MasterIntent.PROJECT_MESSAGE and not message:
                raise RoutingError("project_message route requires a message")
            if kind is MasterIntent.META and not message:
                raise RoutingError("meta route requires a message")
            if kind is MasterIntent.PENDING_INPUT_ANSWER:
                if not pending_id or (validate_live_targets and pending_id not in pending_ids):
                    raise RoutingError(
                        "pending_input_answer requires a currently open exact pending_id",
                        kind=RoutingErrorKind.STALE_TARGET,
                        user_message="That pending question is no longer open.",
                    )
                if not message:
                    raise RoutingError("pending_input_answer requires a message")

            control = self._optional_string(row.get("control"))
            if kind is MasterIntent.CONTROL and control not in {
                "quit",
                "clear_tasks",
                "voice_on",
                "voice_off",
                "voice_toggle",
            }:
                raise RoutingError("control route names an unsupported command")
            if kind is not MasterIntent.CONTROL and control is not None:
                raise RoutingError(f"{kind.value} route cannot name a control")
            if kind is MasterIntent.NO_ACTION and snapshot.get("input_source") != "voice":
                raise RoutingError(
                    "no_action is allowed only for voice input; "
                    "this is typed/inbox input — route it as a task, conversation, or status query",
                    repairable=True,
                )

            key = (kind, project, task_id or pending_id)
            if key in seen and kind is not MasterIntent.TASK:
                raise RoutingError("duplicate route")
            seen.add(key)
            routes.append(
                MasterRoute(
                    kind=kind,
                    project=project,
                    task_id=task_id,
                    pending_id=pending_id,
                    title=title,
                    description=description,
                    acceptance_criteria=criteria,
                    message=message,
                    control=control,
                )
            )
        if any(route.kind is MasterIntent.NO_ACTION for route in routes) and len(routes) != 1:
            raise RoutingError("no_action must be the sole route", repairable=False)
        return MasterDecision(tuple(routes), answer=answer, confidence=confidence)

    def _clarification(
        self, value: object, snapshot: dict[str, Any]
    ) -> MasterClarification | None:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise RoutingError("clarification must be an object or null")
        question = self._bounded_string(value.get("question"), "clarification question", 500)
        if not question:
            raise RoutingError("clarification requires a question")
        candidates = self._candidates(snapshot)

        def values(name: str, valid: set[str]) -> tuple[str, ...]:
            row = value.get(name, [])
            if not isinstance(row, list):
                raise RoutingError(f"clarification {name} must be a list")
            result = tuple(str(item) for item in row)
            unknown = set(result) - valid
            if unknown:
                raise RoutingError(f"clarification {name} contains unknown IDs: {sorted(unknown)}")
            return result

        return MasterClarification(
            question,
            values("candidate_projects", set(candidates["projects"])),
            values("candidate_task_ids", set(candidates["task_ids"])),
            values("candidate_pending_ids", set(candidates["pending_ids"])),
        )

    def _canonical_project(self, value: object) -> str:
        project = self._aliases.get(str(value).casefold())
        if project is None or project not in self._project_names:
            raise RoutingError(
                f"unknown project: {value}",
                kind=RoutingErrorKind.UNKNOWN_PROJECT,
                user_message="Which configured project should receive this request?",
            )
        return project

    @staticmethod
    def _bounded_string(value: object, name: str, limit: int) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise RoutingError(f"{name} must be a string")
        result = value.strip()
        if len(result) > limit:
            raise RoutingError(f"{name} exceeds {limit} characters")
        return result

    @staticmethod
    def _optional_string(value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise RoutingError("optional target fields must be strings or null")
        return value.strip() or None

    @staticmethod
    def _project_tasks(
        project: dict[str, Any], states: tuple[str, ...]
    ) -> list[dict[str, Any]]:
        grouped = project.get("tasks")
        task_groups = grouped if isinstance(grouped, dict) else project
        return [
            task
            for state in states
            for task in task_groups.get(state, [])
            if isinstance(task, dict)
        ]

    @staticmethod
    def _is_compatible_pending(pending: object) -> bool:
        return (
            isinstance(pending, dict)
            and pending.get("status") == "open"
            and pending.get("kind") != "route_clarification"
        )

    @staticmethod
    def _candidates(snapshot: dict[str, Any]) -> dict[str, list[str]]:
        return {
            "projects": [str(project["name"]) for project in snapshot.get("projects", [])],
            "task_ids": [
                str(task["id"])
                for project in snapshot.get("projects", [])
                for task in MasterLLMRouter._project_tasks(
                    project, ("active", "queued", "waiting", "held")
                )
            ],
            "pending_ids": [
                str(pending["id"])
                for pending in snapshot.get("pending_inputs", [])
                if MasterLLMRouter._is_compatible_pending(pending)
            ],
        }
