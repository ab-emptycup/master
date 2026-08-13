from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from master.config import ProjectConfig
from master.core.models import (
    Notification,
    NotificationLevel,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
)
from master.core.queue import NotificationBus
from master.core.router import InputRouter, RouteKind
from master.core.state import StateStore


def projects(tmp_path: Path) -> tuple[ProjectConfig, ...]:
    return (
        ProjectConfig("master", tmp_path, ("master-repo",)),
        ProjectConfig("podium", tmp_path, ("pod",)),
    )


def test_router_prefers_explicit_project(tmp_path: Path) -> None:
    route = InputRouter(projects(tmp_path)).route("fix auth on podium", "master")

    assert route.kind is RouteKind.PROJECT
    assert route.project == "podium"
    assert route.is_new_task


def test_router_classifies_meta_feedback(tmp_path: Path) -> None:
    route = InputRouter(projects(tmp_path)).route("the system sends too many notifications")

    assert route.kind is RouteKind.META


def test_router_uses_context_and_detects_correction(tmp_path: Path) -> None:
    route = InputRouter(projects(tmp_path)).route("no, do not merge that", "podium")

    assert route.project == "podium"
    assert route.is_correction


def test_router_reports_ambiguous_without_context(tmp_path: Path) -> None:
    route = InputRouter(projects(tmp_path)).route("looks good")

    assert route.kind is RouteKind.AMBIGUOUS


def test_state_round_trip(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    notification = Notification("podium", "decision needed", NotificationLevel.INPUT, True)
    record = SessionRecord(
        "session-record",
        SessionRole.WORKER,
        "podium",
        "http://localhost:1234",
        1234,
        SessionStatus.BUSY,
        session_id="oc-session",
        task_id="task-1",
        cwd="/tmp/worktree",
        branch="master/task-1",
        pid=10,
        assignment="worker:1 → persistence",
        token_count=321,
        last_activity_at="2026-08-13T12:00:00+00:00",
    )
    state = RuntimeState(
        sessions={record.id: record},
        pending_inputs=[notification],
        last_project="podium",
        active_tasks={"podium": ["task-1"]},
    )

    store.save(state)
    restored = store.load()

    assert restored.to_dict() == state.to_dict()


def test_state_migrates_legacy_scalar_task_state() -> None:
    restored = RuntimeState.from_dict(
        {
            "version": 1,
            "active_tasks": {"podium": "task-1"},
            "waiting_tasks": {"podium": "task-1"},
        }
    )

    assert restored.version == 5
    assert restored.active_tasks == {"podium": ["task-1"]}
    assert restored.waiting_tasks == {"podium": ["task-1"]}


def test_state_store_quarantines_corruption(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    tmp_path.mkdir(exist_ok=True)
    store.path.write_text("not-json", encoding="utf-8")

    with pytest.raises(ValueError, match="invalid runtime state"):
        store.load()
    assert (tmp_path / "runtime.corrupt.json").exists()


@pytest.mark.asyncio
async def test_notification_bus_batches_and_tracks_pending(tmp_path: Path) -> None:
    bus = NotificationBus(tmp_path / "notifications.jsonl")
    first = Notification("master", "started")
    second = Notification("podium", "choose", NotificationLevel.INPUT, True)
    await bus.publish(first)
    await bus.publish(second)

    batch = await bus.next_batch(0.01)

    assert batch == [first, second]
    assert bus.pending == (second,)
    assert bus.resolve(second.id) is second
    rows = [json.loads(line) for line in bus.history_path.read_text().splitlines()]
    assert [row["message"] for row in rows] == ["started", "choose"]


def test_notification_bus_restores_pending(tmp_path: Path) -> None:
    bus = NotificationBus(tmp_path / "notifications.jsonl")
    pending = Notification("master", "answer", needs_input=True)

    bus.restore_pending([pending])

    assert bus.pending == (pending,)


@pytest.mark.asyncio
async def test_notification_bus_does_not_replay_restored_pending(tmp_path: Path) -> None:
    bus = NotificationBus(tmp_path / "notifications.jsonl")
    pending = Notification("master", "answer", needs_input=True)

    bus.restore_pending([pending])

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(bus.next_batch(0), 0.01)
