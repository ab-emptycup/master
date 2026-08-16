from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from master.config import MasterConfig, ProjectConfig
from master.core.models import RuntimeState, SessionRecord, SessionRole, SessionStatus
from master.core.status import StatusService
from master.harness.acp import OpenCodeClient
from master.harness.router import (
    MASTER_PROMPT_VERSION,
    MASTER_SYSTEM_PROMPT,
    MASTER_TOOL_POLICY_VERSION,
    MasterIntent,
    MasterLLMRouter,
    RoutingError,
    RoutingErrorKind,
    master_tool_policy,
)
from master.harness.session import SessionHandle
from master.tracking.backlog import BacklogStore
from master.tracking.tasks import Task


def decision(**changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "schema_version": 1,
        "answer": None,
        "routes": [],
        "clarification": None,
        "confidence": 0.9,
    }
    value.update(changes)
    return value


def route(kind: str, **changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "kind": kind,
        "project": None,
        "task_id": None,
        "pending_id": None,
        "title": "",
        "description": "",
        "acceptance_criteria": [],
        "message": "",
        "control": None,
    }
    value.update(changes)
    return value


class FakeRegistry:
    def __init__(self, *payloads: dict[str, Any]) -> None:
        self.payloads = list(payloads)
        self.state = RuntimeState()
        self.handles: dict[str, SessionHandle] = {}
        self.start_kwargs: dict[str, Any] = {}
        self.prompts: list[str] = []
        self.schemas: list[dict[str, object]] = []
        self.created_sessions: list[str] = []
        self.deleted_sessions: list[str] = []
        self.models: list[str | None] = []

    async def start(
        self,
        role: SessionRole,
        project: str,
        cwd: Path,
        system_prompt: str,
        **kwargs: Any,
    ) -> SessionHandle:
        self.start_kwargs = kwargs
        record = SessionRecord(
            "master-router",
            role,
            project,
            "http://example.test",
            1234,
            SessionStatus.IDLE,
            session_id="session",
            cwd=str(cwd),
            system_prompt_version=kwargs.get("system_prompt_version", 0),
            tool_policy_version=kwargs.get("tool_policy_version", 0),
        )
        client = OpenCodeClient(record.url)
        registry = self

        async def fake_create_session(title: str, **_: Any) -> dict[str, Any]:
            session_id = f"ephemeral-{len(registry.created_sessions)}"
            registry.created_sessions.append(session_id)
            return {"id": session_id}

        async def fake_prompt(
            session_id: str, text: str, **kw: Any
        ) -> dict[str, Any]:
            registry.prompts.append(text)
            registry.models.append(kw.get("model"))
            payload = registry.payloads.pop(0)
            return {"parts": [{"type": "text", "text": json.dumps(payload)}]}

        async def fake_delete(session_id: str) -> None:
            registry.deleted_sessions.append(session_id)

        client.create_session = fake_create_session  # type: ignore[assignment]
        client.prompt = fake_prompt  # type: ignore[assignment]
        client.delete_session = fake_delete  # type: ignore[assignment]
        handle = SessionHandle(record, client, system_prompt)
        self.handles[record.id] = handle
        return handle

    async def send(
        self,
        _: SessionHandle,
        text: str,
        **_kwargs: object,
    ) -> dict[str, Any]:
        self.prompts.append(text)
        payload = self.payloads.pop(0)
        return {"info": {"structured": payload}, "parts": []}

    async def stop(self, record_id: str) -> None:
        self.handles.pop(record_id, None)


def snapshot(*, source: str = "typed") -> dict[str, Any]:
    return {
        "input_source": source,
        "projects": [
            {
                "name": "alpha",
                "aliases": ["a"],
                "active": [{"id": "active-1", "title": "Active", "state": "started"}],
                "waiting": [{"id": "waiting-1", "title": "Waiting", "state": "started"}],
                "queued": [],
            },
            {"name": "beta", "aliases": [], "active": [], "waiting": [], "queued": []},
        ],
        "pending_inputs": [
            {"id": "pending-1", "status": "open", "project": "alpha", "options": []}
        ],
    }


def router(tmp_path: Path, registry: FakeRegistry | None = None) -> MasterLLMRouter:
    return MasterLLMRouter(
        tmp_path,
        (ProjectConfig("alpha", tmp_path, ("a",)), ProjectConfig("beta", tmp_path)),
        registry or FakeRegistry(),  # type: ignore[arg-type]
        data_dir=tmp_path / "data",
    )


def test_master_prompt_routes_managed_project_configuration_to_master() -> None:
    assert "managed projects" in MASTER_SYSTEM_PROMPT
    assert "task routes for the master project" in MASTER_SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_master_router_uses_structured_output_scoped_policy_and_compaction(
    tmp_path: Path,
) -> None:
    payload = decision(
        answer="I can queue that.",
        routes=[
            route(
                "task",
                project="a",
                title="Add audit log",
                description="Record changes",
                acceptance_criteria=["Events are persisted"],
            )
        ],
    )
    registry = FakeRegistry(payload)
    instance = router(tmp_path, registry)

    result = await instance.route("please add auditing", snapshot(), input_id="input-1")

    assert result.answer == "I can queue that."
    assert result.routes[0].project == "alpha"
    assert result.routes[0].kind is MasterIntent.TASK
    assert "json_schema" not in registry.prompts[0] or '"id": "input-1"' in registry.prompts[0]
    assert '"id": "input-1"' in registry.prompts[0]
    policy = registry.start_kwargs["permission_policy"]
    assert policy["*"] == "deny"
    assert policy["read"]["*"] == "deny"
    assert policy["glob"]["*"] == policy["grep"]["*"] == "deny"
    assert policy["glob"][f"{tmp_path.resolve()}/**"] == "allow"
    assert policy["grep"]["**/.env"] == "deny"
    assert policy.get("bash", "deny") == "deny"
    assert registry.start_kwargs["process_config"]["compaction"]["auto"] is True
    assert registry.start_kwargs["system_prompt_version"] == MASTER_PROMPT_VERSION
    assert registry.start_kwargs["tool_policy_version"] == MASTER_TOOL_POLICY_VERSION


@pytest.mark.asyncio
async def test_semantic_failure_gets_one_complete_repair_turn(tmp_path: Path) -> None:
    registry = FakeRegistry(
        decision(routes=[route("task", project="alpha", title="Incomplete")]),
        decision(
            routes=[
                route(
                    "task",
                    project="alpha",
                    title="Complete",
                    description="Implement it",
                    acceptance_criteria=["Tests pass"],
                )
            ]
        ),
    )
    instance = router(tmp_path, registry)

    result = await instance.route("implement it", snapshot())

    assert result.routes[0].title == "Complete"
    assert len(registry.prompts) == 2
    assert "complete replacement decision" in registry.prompts[1]
    assert "task route requires title" in registry.prompts[1]


@pytest.mark.asyncio
async def test_failed_repair_reports_second_attempt(tmp_path: Path) -> None:
    invalid = decision(routes=[route("task", project="alpha", title="Incomplete")])
    instance = router(tmp_path, FakeRegistry(invalid, invalid))

    with pytest.raises(RoutingError) as raised:
        await instance.route("implement it", snapshot())

    assert raised.value.repair_attempt == 1


def test_low_confidence_clarification_is_accepted(tmp_path: Path) -> None:
    instance = router(tmp_path)
    result = instance.from_dict(
        decision(
            confidence=0.1,
            clarification={
                "question": "Which project?",
                "candidate_projects": ["alpha", "beta"],
                "candidate_task_ids": [],
                "candidate_pending_ids": [],
            },
        ),
        snapshot(),
    )

    assert result.clarification is not None
    assert result.clarification.question == "Which project?"


def test_low_confidence_action_requires_repair(tmp_path: Path) -> None:
    instance = router(tmp_path)
    with pytest.raises(RoutingError) as raised:
        instance.from_dict(decision(answer="Maybe", confidence=0.2), snapshot())
    assert raised.value.kind is RoutingErrorKind.LOW_CONFIDENCE
    assert raised.value.repairable


def test_pending_answer_requires_open_exact_id(tmp_path: Path) -> None:
    instance = router(tmp_path)
    valid = instance.from_dict(
        decision(routes=[route("pending_input_answer", pending_id="pending-1", message="yes")]),
        snapshot(),
    )
    assert valid.routes[0].pending_id == "pending-1"

    with pytest.raises(RoutingError, match="open exact pending_id"):
        instance.from_dict(
            decision(routes=[route("pending_input_answer", pending_id="wrong", message="yes")]),
            snapshot(),
        )


def test_pending_answer_excludes_master_route_clarification(tmp_path: Path) -> None:
    instance = router(tmp_path)
    current = snapshot()
    current["pending_inputs"].append(
        {
            "id": "master-route-1",
            "kind": "route_clarification",
            "status": "open",
            "project": "master",
            "options": [],
        }
    )

    with pytest.raises(RoutingError, match="open exact pending_id"):
        instance.from_dict(
            decision(
                routes=[
                    route(
                        "pending_input_answer",
                        pending_id="master-route-1",
                        message="Use alpha",
                    )
                ]
            ),
            current,
        )

    assert "master-route-1" not in instance._candidates(current)["pending_ids"]


def test_whole_decision_rejects_mixed_clarification_and_routes(tmp_path: Path) -> None:
    instance = router(tmp_path)
    with pytest.raises(RoutingError, match="mutually exclusive"):
        instance.from_dict(
            decision(
                answer="answer",
                clarification={
                    "question": "Which?",
                    "candidate_projects": [],
                    "candidate_task_ids": [],
                    "candidate_pending_ids": [],
                },
            ),
            snapshot(),
        )


def test_no_action_is_voice_only_and_must_be_sole_route(tmp_path: Path) -> None:
    instance = router(tmp_path)
    result = instance.from_dict(
        decision(routes=[route("no_action")]), snapshot(source="voice")
    )
    assert result.routes[0].kind is MasterIntent.NO_ACTION

    with pytest.raises(RoutingError, match="only for voice"):
        instance.from_dict(decision(routes=[route("no_action")]), snapshot())


@pytest.mark.asyncio
async def test_routes_reuse_master_process_and_delete_temporary_sessions(tmp_path: Path) -> None:
    registry = FakeRegistry(*(decision(answer="ok") for _ in range(101)))
    instance = router(tmp_path, registry)

    first = await instance.ensure_session()
    for _ in range(101):
        await instance.route("status", snapshot())

    assert await instance.ensure_session() is first
    assert len(registry.created_sessions) == 101
    assert registry.deleted_sessions == registry.created_sessions


@pytest.mark.asyncio
async def test_stale_restored_master_session_is_replaced(tmp_path: Path) -> None:
    registry = FakeRegistry()
    instance = router(tmp_path, registry)
    handle = await registry.start(SessionRole.MASTER, "__master__", tmp_path, "old")
    instance.handle = None

    await instance.bind_restored()

    assert handle.record.id not in registry.handles
    assert instance.handle is None


def test_master_tool_policy_denies_secret_reads_after_root_allow(tmp_path: Path) -> None:
    policy = master_tool_policy((tmp_path,))
    read = policy["read"]
    assert list(read)[-1] == "**/*token*"
    assert read[f"{tmp_path.resolve()}/**"] == "allow"
    assert read["**/.env"] == "deny"
    assert policy["glob"]["**/.env"] == "deny"
    assert policy["grep"]["**/*credential*"] == "deny"


def test_feedback_targets_task_from_shared_status_snapshot(tmp_path: Path) -> None:
    project = ProjectConfig("alpha", tmp_path)
    config = MasterConfig(tmp_path, tmp_path / "data", (project,))
    backlogs = BacklogStore(config.data_dir / "backlogs")
    task = Task.create("Accept feedback")
    backlogs.for_project("alpha").add(task)
    status = StatusService(config, RuntimeState(), backlogs).snapshot()
    instance = MasterLLMRouter(tmp_path, (project,), FakeRegistry())

    result = instance.from_dict(
        decision(
            routes=[
                route(
                    "feedback",
                    project="alpha",
                    task_id=task.id,
                    message="Use the shared status shape.",
                )
            ]
        ),
        status,
    )

    assert result.routes[0].task_id == task.id
