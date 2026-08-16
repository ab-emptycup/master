from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from master.config import ProjectConfig
from master.core.models import (
    InputRecord,
    InputStatus,
    ManagerActivity,
    ManagerPhase,
    Notification,
    NotificationCategory,
    NotificationLevel,
    PendingInput,
    PendingInputKind,
    PendingInputStatus,
    ReplyReference,
    RepositoryAction,
    RepositoryActionKind,
    RepositoryActionStatus,
    RepositoryGate,
    RepositoryGateStatus,
    RestartRequest,
    RestartStatus,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
    StashEntry,
    StashSet,
    StashSetStatus,
    TaskRef,
    WorkerArtifact,
    WorkerArtifactStatus,
)
from master.core.queue import NotificationBus
from master.core.router import InputRouter, RouteKind
from master.core.state import StateStore


def projects(tmp_path: Path) -> tuple[ProjectConfig, ...]:
    return (
        ProjectConfig("master", tmp_path, ("master-repo",)),
        ProjectConfig("podium", tmp_path, ("pod",)),
    )


def test_pending_notification_refresh_preserves_resolving_claim() -> None:
    notification = Notification(
        "alpha",
        "Choose an action",
        needs_input=True,
        pending_id="pending-1",
        pending_revision=2,
    )
    pending = PendingInput(
        "pending-1",
        PendingInputKind.REPOSITORY_GATE,
        PendingInputStatus.RESOLVING,
        notification.message,
        notification_id=notification.id,
        revision=2,
        claimed_response="stash",
    )

    refreshed = PendingInput.from_notification(notification, pending)

    assert refreshed.status is PendingInputStatus.RESOLVING
    assert refreshed.claimed_response == "stash"


def test_reply_reference_omits_nested_reply_metadata() -> None:
    reference = ReplyReference.from_notification(
        Notification(
            "alpha",
            "Original message",
            data={"author": "Ada", "reply_reference": {"message": "older reply"}},
        )
    )

    assert reference.data == {"author": "Ada"}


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
        system_prompt_version=3,
        tool_policy_version=4,
        latest_input_tokens=200,
        latest_output_tokens=40,
        latest_cache_read_tokens=50,
        cache_read_token_count=150,
        latest_cache_write_tokens=5,
        latest_context_tokens=250,
        last_activity_at="2026-08-13T12:00:00+00:00",
    )
    state = RuntimeState(
        sessions={record.id: record},
        pending_inputs=[notification],
        last_project="podium",
        active_tasks={"podium": ["task-1"]},
        voice_enabled=True,
        stream_position=12.0,
        stream_at_end=False,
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

    assert restored.version == 8
    assert restored.active_tasks == {"podium": ["task-1"]}
    assert restored.waiting_tasks == {"podium": ["task-1"]}


def test_state_migrates_legacy_pending_route_with_question() -> None:
    notification = Notification(
        "master",
        "Which color?",
        NotificationLevel.INPUT,
        True,
        context_id="master-route",
    )

    restored = RuntimeState.from_dict(
        {
            "version": 6,
            "pending_route": "change the response color",
            "pending_inputs": [notification.to_dict()],
        }
    )

    assert restored.pending_route is not None
    assert restored.pending_route.request == "change the response color"
    assert restored.pending_route.question == "Which color?"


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
    assert bus.history == (pending,)
    assert NotificationBus(bus.history_path).history == (pending,)


@pytest.mark.asyncio
async def test_notification_bus_does_not_replay_restored_pending(tmp_path: Path) -> None:
    bus = NotificationBus(tmp_path / "notifications.jsonl")
    pending = Notification("master", "answer", needs_input=True)

    bus.restore_pending([pending])

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(bus.next_batch(0), 0.01)


@pytest.mark.asyncio
async def test_notification_bus_clears_history_without_resolving_pending(tmp_path: Path) -> None:
    bus = NotificationBus(tmp_path / "notifications.jsonl")
    pending = Notification("master", "answer", needs_input=True)
    await bus.publish(Notification("master", "started"))
    await bus.publish(pending)

    bus.clear_history()

    assert bus.history == ()
    assert bus.pending == (pending,)
    assert bus.history_path.exists()
    assert [item.message for item in NotificationBus(bus.history_path).history] == [
        "started",
        "answer",
    ]
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(bus.next_batch(0), 0.01)


@pytest.mark.asyncio
async def test_notification_bus_restores_order_and_deduplicates_reloads(tmp_path: Path) -> None:
    path = tmp_path / "notifications.jsonl"
    first = Notification("master", "first", id="message-1")
    second = Notification(
        "master",
        "second",
        id="message-2",
        use_theme_foreground=True,
    )
    path.write_text(
        "\n".join(
            [
                json.dumps(first.to_dict()),
                json.dumps(second.to_dict()),
                json.dumps(first.to_dict()),
                "incomplete",
            ]
        ),
        encoding="utf-8",
    )

    restored = NotificationBus(path)
    third = Notification("master", "third", id="message-3")
    await restored.publish(third)
    await restored.publish(first)
    reloaded = NotificationBus(path)

    assert [item.id for item in restored.history] == ["message-1", "message-2", "message-3"]
    assert [item.message for item in reloaded.history] == ["first", "second", "third"]
    assert reloaded.history[1].use_theme_foreground is True
    assert len(path.read_text(encoding="utf-8").splitlines()) == 5


@pytest.mark.asyncio
async def test_notification_publish_retries_after_state_save_failure(tmp_path: Path) -> None:
    attempts = 0

    def save(_: Notification | None) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("state unavailable")

    bus = NotificationBus(tmp_path / "notifications.jsonl", on_change=save)
    notification = Notification("master", "answer needed", needs_input=True)

    with pytest.raises(OSError, match="state unavailable"):
        await bus.publish(notification)
    await bus.publish(notification)

    assert attempts == 2
    assert bus.pending == (notification,)
    assert bus.history == (notification,)


def test_notification_v2_round_trip_and_unknown_category_fallback() -> None:
    notification = Notification(
        "podium",
        "Choose",
        NotificationLevel.INPUT,
        True,
        context_id="task-1",
        category=NotificationCategory.REQUIRED_INPUT,
        task_id="task-1",
        worker_id="worker-1",
        pending_id="pending-1",
        pending_revision=3,
        supersedes_notification_id="old-notification",
        data={"choices": ["yes", "no"]},
    )

    restored = Notification.from_dict(notification.to_dict())
    unknown = Notification.from_dict({**notification.to_dict(), "category": "future-event"})

    assert restored.to_dict() == notification.to_dict()
    assert restored.schema_version == 2
    assert unknown.category is NotificationCategory.INTERNAL_DIAGNOSTIC


@pytest.mark.asyncio
async def test_pending_revisions_append_new_notifications(tmp_path: Path) -> None:
    bus = NotificationBus(tmp_path / "notifications.jsonl")
    first = Notification(
        "master",
        "Choose one",
        NotificationLevel.INPUT,
        True,
        context_id="master-route",
    )
    await bus.publish_or_replace_pending(first)
    replacement = Notification(
        "master",
        "Choose again",
        NotificationLevel.INPUT,
        True,
        context_id="master-route",
    )

    await bus.publish_or_replace_pending(replacement)

    assert replacement.id != first.id
    assert replacement.pending_id == first.pending_id
    assert replacement.pending_revision == 2
    assert replacement.supersedes_notification_id == first.id
    assert bus.pending == (replacement,)
    assert [item.id for item in bus.history] == [first.id, replacement.id]

    restored = NotificationBus(bus.history_path)
    restored.restore_pending([replacement])
    assert restored.history == (replacement,)


def test_v7_input_and_pending_migration_is_idempotent() -> None:
    pending = Notification(
        "master",
        "Which project?",
        NotificationLevel.INPUT,
        True,
        context_id="master-route",
        id="notification-1",
        created_at="2026-08-13T12:00:00+00:00",
    )
    legacy = {
        "version": 7,
        "processed_inputs": ["input-1", "input-2"],
        "routing_receipts": {"input-1": {"routes": [{"kind": "task"}]}},
        "completed_route_actions": {"input-1": [0]},
        "pending_route": {
            "request": "ship it",
            "question": "Which project?",
            "source": "typed",
            "expires_at": "2026-08-13T13:00:00+00:00",
            "created_at": "2026-08-13T12:00:00+00:00",
        },
        "pending_inputs": [pending.to_dict()],
        "stream_position": 4.0,
        "stream_at_end": False,
    }

    migrated = RuntimeState.from_dict(legacy)
    saved = migrated.to_dict()
    restored = RuntimeState.from_dict(saved)

    assert restored.to_dict() == saved
    assert saved["version"] == 8
    assert set(restored.input_records) == {"input-1", "input-2"}
    assert restored.input_records["input-1"].status is InputStatus.ROUTED
    assert restored.input_records["input-1"].route_effects[0]["status"] == "applied"
    assert restored.input_records["input-2"].decision_receipt is None
    typed_pending = restored.pending_inputs["notification-1"]
    assert typed_pending.kind is PendingInputKind.ROUTE_CLARIFICATION
    assert typed_pending.status is PendingInputStatus.OPEN
    assert typed_pending.original_request == "ship it"
    assert restored.stream_position == 4.0
    assert restored.stream_at_end is False


def test_state_store_read_only_load_never_quarantines_corruption(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    tmp_path.mkdir(exist_ok=True)
    store.path.write_text("not-json", encoding="utf-8")

    with pytest.raises(ValueError, match="invalid runtime state at"):
        store.load_read_only()

    assert store.path.read_text(encoding="utf-8") == "not-json"
    assert not (tmp_path / "runtime.corrupt.json").exists()


def test_runtime_v8_round_trips_typed_input_record() -> None:
    record = InputRecord(
        id="input-1",
        source="typed",
        text="status",
        status=InputStatus.ROUTED,
        attempts=1,
    )
    state = RuntimeState(input_records={record.id: record})

    assert RuntimeState.from_dict(state.to_dict()).to_dict() == state.to_dict()


def test_runtime_v8_round_trips_repository_and_activity_records() -> None:
    task_ref = TaskRef("podium", "task-1")
    gate = RepositoryGate(
        "gate-1",
        "/repo",
        "/repo/.git",
        "/repo",
        "fingerprint",
        RepositoryGateStatus.HELD,
        (task_ref,),
        task_ref,
        "pending-1",
        "action-1",
        None,
        "2026-08-13T12:00:00+00:00",
        "2026-08-13T12:01:00+00:00",
    )
    action = RepositoryAction(
        "action-1",
        RepositoryActionKind.STASH,
        RepositoryActionStatus.RUNNING,
        "/repo",
        ("/repo/.git",),
        None,
        gate.id,
        (task_ref,),
        {"before": "fingerprint"},
        {},
        None,
        gate.created_at,
        gate.updated_at,
    )
    stash = StashSet(
        "stash-1",
        gate.id,
        gate.checkout_id,
        (task_ref,),
        StashSetStatus.STASHED,
        (
            StashEntry(
                "/repo",
                ".",
                "a" * 40,
                "refs/master/stashes/stash-1/0",
                "fingerprint",
                "stashed",
            ),
        ),
        None,
        gate.created_at,
        gate.updated_at,
    )
    artifact = WorkerArtifact(
        "artifact-1",
        "podium",
        "task-1",
        "session-1",
        "/repo",
        "/repo/.git",
        "/worktree",
        "master/task-1",
        "refs/heads/main",
        "b" * 40,
        "b" * 40,
        "c" * 40,
        WorkerArtifactStatus.AWAITING_REVIEW,
        "implementation",
        None,
        gate.created_at,
        gate.updated_at,
    )
    activity = ManagerActivity(
        ManagerPhase.WORKING,
        "task-1",
        1,
        {"task-1": {"phase": "workers 0/1", "planned_workers": 1}},
        "manager-1",
        gate.updated_at,
    )
    restart = RestartRequest(
        "restart-1",
        RestartStatus.WAITING_FOR_IDLE,
        ("core/models.py",),
        None,
        None,
        gate.created_at,
        gate.updated_at,
        None,
    )
    state = RuntimeState(
        repository_gates={gate.checkout_id: gate},
        repository_actions={action.id: action},
        stash_sets={stash.id: stash},
        worker_artifacts={artifact.id: artifact},
        manager_activity={"podium": activity},
        restart_request=restart,
        stream_show_task_updates=True,
        stream_hidden_before=gate.updated_at,
    )

    assert RuntimeState.from_dict(state.to_dict()).to_dict() == state.to_dict()


def test_state_store_bounds_terminal_journals_and_keeps_nonterminal_records(
    tmp_path: Path,
) -> None:
    pending_inputs = {
        f"pending-{index}": PendingInput(
            f"pending-{index}",
            PendingInputKind.CONTROL_CONFIRMATION,
            PendingInputStatus.RESOLVED,
            "resolved",
            updated_at=f"2026-08-13T12:00:00.{index:06d}+00:00",
        )
        for index in range(1005)
    }
    pending_inputs.update(
        {
            "pending-open": PendingInput(
                "pending-open",
                PendingInputKind.TASK_QUESTION,
                PendingInputStatus.OPEN,
                "open",
            ),
            "pending-resolving": PendingInput(
                "pending-resolving",
                PendingInputKind.TASK_QUESTION,
                PendingInputStatus.RESOLVING,
                "resolving",
            ),
        }
    )
    terminal_statuses = (
        RepositoryActionStatus.SUCCEEDED,
        RepositoryActionStatus.FAILED,
        RepositoryActionStatus.CANCELLED,
    )
    actions = {
        f"action-{index}": RepositoryAction(
            f"action-{index}",
            RepositoryActionKind.CLEANUP,
            terminal_statuses[index % len(terminal_statuses)],
            "/repo",
            (),
            None,
            None,
            (),
            {},
            {},
            None,
            "2026-08-13T12:00:00+00:00",
            f"2026-08-13T12:00:00.{index:06d}+00:00",
        )
        for index in range(1005)
    }
    for status in (
        RepositoryActionStatus.QUEUED,
        RepositoryActionStatus.RUNNING,
        RepositoryActionStatus.WAITING_MANAGER,
        RepositoryActionStatus.INTERRUPTED,
    ):
        action_id = f"action-{status.value}"
        actions[action_id] = RepositoryAction(
            action_id,
            RepositoryActionKind.CLEANUP,
            status,
            "/repo",
            (),
            None,
            None,
            (),
            {},
            {},
            None,
            "2026-08-13T12:00:00+00:00",
            "2026-08-13T12:00:00+00:00",
        )

    state = RuntimeState(pending_inputs=pending_inputs, repository_actions=actions)
    store = StateStore(tmp_path)
    store.save(state)
    restored = store.load()

    assert len(restored.pending_inputs) == 1002
    assert "pending-4" not in restored.pending_inputs
    assert {"pending-open", "pending-resolving"} <= restored.pending_inputs.keys()
    assert len(restored.repository_actions) == 1004
    assert "action-4" not in restored.repository_actions
    assert {
        "action-queued",
        "action-running",
        "action-waiting_manager",
        "action-interrupted",
    } <= restored.repository_actions.keys()
    assert restored.to_dict() == state.to_dict()


def test_migrated_state_pruning_preserves_all_journal_references(tmp_path: Path) -> None:
    task_ref = TaskRef("podium", "task-1")
    timestamp = "2026-08-13T12:00:00+00:00"
    pending_inputs = {
        f"pending-{index}": PendingInput(
            f"pending-{index}",
            PendingInputKind.CONTROL_CONFIRMATION,
            PendingInputStatus.RESOLVED,
            "resolved",
            resolution_effect_id="action-3" if index == 5 else None,
            updated_at=f"2026-08-13T12:00:00.{index:06d}+00:00",
        ).to_dict()
        for index in range(1005)
    }
    actions = {
        f"action-{index}": RepositoryAction(
            f"action-{index}",
            RepositoryActionKind.CLEANUP,
            RepositoryActionStatus.SUCCEEDED,
            "/repo",
            (),
            None,
            None,
            (),
            {},
            {},
            None,
            timestamp,
            f"2026-08-13T12:00:00.{index:06d}+00:00",
        ).to_dict()
        for index in range(1005)
    }
    legacy = {
        "version": 7,
        "pending_inputs": pending_inputs,
        "repository_actions": actions,
        "repository_gates": {
            "/repo": RepositoryGate(
                "gate-1",
                "/repo",
                "/repo/.git",
                "/repo",
                "fingerprint",
                RepositoryGateStatus.RELEASED,
                (task_ref,),
                task_ref,
                "pending-0",
                "action-0",
                None,
                timestamp,
                timestamp,
            ).to_dict()
        },
        "stash_sets": {
            "stash-1": StashSet(
                "stash-1",
                "gate-1",
                "/repo",
                (task_ref,),
                StashSetStatus.RESTORED,
                (),
                "pending-1",
                timestamp,
                timestamp,
            ).to_dict()
        },
        "restart_request": RestartRequest(
            "restart-1",
            RestartStatus.CANCELLED,
            (),
            "pending-2",
            None,
            timestamp,
            timestamp,
            None,
        ).to_dict(),
        "input_records": {
            "input-1": InputRecord(
                "input-1",
                "typed",
                "answer",
                InputStatus.ROUTED,
                decision_receipt={"routes": [{"pending_id": "pending-3"}]},
                pending_input_id="pending-3",
                route_effects=(
                    {
                        "id": "action-1",
                        "route_index": 0,
                        "status": "applied",
                        "result_reference": {
                            "pending_input_id": "pending-4",
                            "action_id": "action-2",
                        },
                    },
                ),
            ).to_dict()
        },
    }
    state = RuntimeState.from_dict(legacy)
    store = StateStore(tmp_path)

    store.save(state)
    restored = store.load()

    assert {f"pending-{index}" for index in range(5)} <= restored.pending_inputs.keys()
    assert {f"action-{index}" for index in range(4)} <= restored.repository_actions.keys()
    assert len(restored.pending_inputs) == 1005
    assert len(restored.repository_actions) == 1004
    assert restored.to_dict() == state.to_dict()

    restored.repository_gates.clear()
    restored.stash_sets.clear()
    restored.restart_request = None
    restored.input_records.clear()
    restored.pending_inputs["pending-5"].resolution_effect_id = None
    store.save(restored)

    reloaded = store.load()
    assert len(reloaded.pending_inputs) == 1000
    assert len(reloaded.repository_actions) == 1000
    assert not ({f"pending-{index}" for index in range(5)} & reloaded.pending_inputs.keys())
    assert not ({f"action-{index}" for index in range(4)} & reloaded.repository_actions.keys())
