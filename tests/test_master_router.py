from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from master.config import ProjectConfig
from master.core.models import RuntimeState, SessionRecord, SessionRole, SessionStatus
from master.harness.acp import OpenCodeClient
from master.harness.router import MasterIntent, MasterLLMRouter, RoutingError
from master.harness.session import SessionHandle


class FakeRegistry:
    def __init__(self, payload: str) -> None:
        self.payload = payload
        self.state = RuntimeState()
        self.handles: dict[str, SessionHandle] = {}
        self.allow_tools: bool | None = None
        self.prompt = ""

    async def start(
        self,
        role: SessionRole,
        project: str,
        cwd: Path,
        system_prompt: str,
        task_id: str | None = None,
        branch: str | None = None,
        *,
        allow_tools: bool = True,
    ) -> SessionHandle:
        self.allow_tools = allow_tools
        record = SessionRecord(
            "master-router",
            role,
            project,
            "http://example.test",
            1234,
            SessionStatus.IDLE,
            session_id="session",
            cwd=str(cwd),
        )
        handle = SessionHandle(record, OpenCodeClient(record.url), system_prompt)
        self.handles[record.id] = handle
        return handle

    async def send(self, _: SessionHandle, text: str) -> dict[str, Any]:
        self.prompt = text
        return {"parts": [{"type": "text", "text": self.payload}]}


def snapshot() -> dict[str, object]:
    return {
        "projects": [
            {
                "name": "alpha",
                "aliases": ["a"],
                "active": [{"id": "active-1", "title": "Active", "state": "started"}],
                "waiting": [{"id": "waiting-1", "title": "Waiting", "state": "started"}],
                "queued": [],
            },
            {
                "name": "beta",
                "aliases": [],
                "active": [],
                "waiting": [],
                "queued": [],
            },
        ]
    }


@pytest.mark.asyncio
async def test_clear_stops_and_forgets_master_session(tmp_path: Path) -> None:
    registry = FakeRegistry("")
    registry.stop = AsyncMock()  # type: ignore[attr-defined,method-assign]
    router = MasterLLMRouter(tmp_path, (), registry)  # type: ignore[arg-type]
    handle = await router.ensure_session()
    router._route_count = 4

    await router.clear()

    registry.stop.assert_awaited_once_with(handle.record.id)
    assert router.handle is None
    assert router._route_count == 0


@pytest.mark.asyncio
async def test_master_router_uses_tool_disabled_session_and_composes_tasks(
    tmp_path: Path,
) -> None:
    registry = FakeRegistry(
        '{"routes":[{"kind":"task","project":"a","title":"Add audit log",'
        '"description":"Record changes","acceptance_criteria":["Events are persisted"]}],'
        '"clarification":null,"confidence":0.9}'
    )
    router = MasterLLMRouter(
        tmp_path,
        (ProjectConfig("alpha", tmp_path, ("a",)), ProjectConfig("beta", tmp_path)),
        registry,  # type: ignore[arg-type]
    )

    decision = await router.route("please add auditing", snapshot())

    assert registry.allow_tools is False
    assert decision.routes[0].kind is MasterIntent.TASK
    assert decision.routes[0].project == "alpha"
    assert decision.routes[0].title == "Add audit log"
    assert decision.routes[0].acceptance_criteria == ("Events are persisted",)
    assert "Runtime snapshot" in registry.prompt


def test_master_router_rejects_unknown_projects_and_low_confidence(tmp_path: Path) -> None:
    router = MasterLLMRouter(
        tmp_path,
        (ProjectConfig("alpha", tmp_path),),
        FakeRegistry("{}"),  # type: ignore[arg-type]
    )

    with pytest.raises(RoutingError, match="unknown project"):
        router.parse(
            '{"routes":[{"kind":"task","project":"unknown","title":"Task"}],"confidence":0.9}',
            snapshot(),
        )
    with pytest.raises(RoutingError, match="confidence too low"):
        router.parse(
            '{"routes":[{"kind":"status","response":"idle"}],"confidence":0.2}',
            snapshot(),
        )


def test_master_router_validates_task_targets_and_status_answers(tmp_path: Path) -> None:
    router = MasterLLMRouter(
        tmp_path,
        (ProjectConfig("alpha", tmp_path), ProjectConfig("beta", tmp_path)),
        FakeRegistry("{}"),  # type: ignore[arg-type]
    )

    answer = router.parse(
        '{"routes":[{"kind":"answer","project":"alpha","task_id":"waiting-1"}],"confidence":0.8}',
        snapshot(),
    )
    status = router.parse(
        '{"routes":[{"kind":"status","response":"One task is active."}],"confidence":0.8}',
        snapshot(),
    )

    assert answer.routes[0].task_id == "waiting-1"
    assert status.routes[0].response == "One task is active."


def test_master_router_replays_validated_receipt_without_live_target(tmp_path: Path) -> None:
    router = MasterLLMRouter(
        tmp_path,
        (ProjectConfig("alpha", tmp_path), ProjectConfig("beta", tmp_path)),
        FakeRegistry("{}"),  # type: ignore[arg-type]
    )
    receipt = {
        "routes": [
            {
                "kind": "answer",
                "project": "alpha",
                "task_id": "waiting-1",
                "title": "",
                "description": "",
                "acceptance_criteria": [],
                "response": "",
                "control": None,
            }
        ],
        "clarification": None,
        "confidence": 0.9,
    }
    changed_snapshot = {
        "projects": [
            {"name": "alpha", "active": [], "waiting": [], "queued": []},
            {"name": "beta", "active": [], "waiting": [], "queued": []},
        ]
    }

    decision = router.from_dict(receipt, changed_snapshot, validate_live_targets=False)

    assert decision.routes[0].task_id == "waiting-1"


def test_master_router_allows_multiple_complete_tasks_for_one_project(
    tmp_path: Path,
) -> None:
    router = MasterLLMRouter(
        tmp_path,
        (ProjectConfig("alpha", tmp_path), ProjectConfig("beta", tmp_path)),
        FakeRegistry("{}"),  # type: ignore[arg-type]
    )
    decision = router.parse(
        '{"routes":['
        '{"kind":"task","project":"alpha","title":"First",'
        '"description":"Do first","acceptance_criteria":["First passes"]},'
        '{"kind":"task","project":"alpha","title":"Second",'
        '"description":"Do second","acceptance_criteria":["Second passes"]}],'
        '"confidence":0.9}',
        snapshot(),
    )

    assert [route.title for route in decision.routes] == ["First", "Second"]


def test_master_router_accepts_voice_no_action_without_project(tmp_path: Path) -> None:
    router = MasterLLMRouter(
        tmp_path,
        (ProjectConfig("alpha", tmp_path),),
        FakeRegistry("{}"),  # type: ignore[arg-type]
    )

    decision = router.parse(
        '{"routes":[{"kind":"no_action","project":null}],"confidence":0.9}',
        {"projects": [], "input_source": "voice"},
    )

    assert len(decision.routes) == 1
    assert decision.routes[0].kind is MasterIntent.NO_ACTION
    assert decision.routes[0].project is None


def test_master_router_rejects_no_action_for_typed_input(tmp_path: Path) -> None:
    router = MasterLLMRouter(
        tmp_path,
        (ProjectConfig("alpha", tmp_path),),
        FakeRegistry("{}"),  # type: ignore[arg-type]
    )

    with pytest.raises(RoutingError, match="only for voice"):
        router.parse(
            '{"routes":[{"kind":"no_action","project":null}],"confidence":0.9}',
            {"projects": [], "input_source": "typed"},
        )


def test_master_router_accepts_general_conversation_response(tmp_path: Path) -> None:
    router = MasterLLMRouter(
        tmp_path,
        (ProjectConfig("alpha", tmp_path),),
        FakeRegistry("{}"),  # type: ignore[arg-type]
    )

    decision = router.parse(
        '{"routes":[{"kind":"conversation","project":null,'
        '"response":"Why did the test pass? It had good assertions."}],"confidence":0.9}',
        snapshot(),
    )

    assert decision.routes[0].kind is MasterIntent.CONVERSATION
    assert decision.routes[0].project is None
    assert decision.routes[0].response.startswith("Why did")


def test_master_router_requires_response_for_general_conversation(tmp_path: Path) -> None:
    router = MasterLLMRouter(
        tmp_path,
        (ProjectConfig("alpha", tmp_path),),
        FakeRegistry("{}"),  # type: ignore[arg-type]
    )

    with pytest.raises(RoutingError, match="requires a response"):
        router.parse(
            '{"routes":[{"kind":"conversation","project":null}],"confidence":0.9}',
            snapshot(),
        )
