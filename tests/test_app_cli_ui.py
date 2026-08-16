from __future__ import annotations

import asyncio
import io
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from master.__main__ import _opencode_document_errors, main
from master.config import MasterConfig
from master.core.loop import MasterApplication, enqueue_input
from master.core.models import (
    InputRecord,
    InputSource,
    InputStatus,
    Notification,
    NotificationCategory,
    NotificationLevel,
    PendingInput,
    PendingInputKind,
    PendingInputStatus,
    ReplyReference,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
    VoiceDraftStatus,
)
from master.core.state import StateStore
from master.harness.manager import ROUTE_EFFECT_TAG, ScheduleAction, ScheduleDecision
from master.harness.router import (
    MasterClarification,
    MasterDecision,
    MasterIntent,
    MasterRoute,
    RoutingError,
)
from master.tracking.backlog import BacklogStore
from master.tracking.tasks import FeedbackStatus, Task, TaskSource, TaskState
from master.ui.layout import SplitLayout
from master.ui.stream import StreamRenderer
from master.ui.tui import MasterTUI
from master.voice.capture import (
    TIMESTAMP_PREFIX,
    VoiceCapture,
    merge_transcript,
    normalize_transcript,
)


def config_file(tmp_path: Path, projects: int = 1) -> Path:
    rows = [
        f'[[projects]]\nname = "project-{index}"\npath = "{tmp_path}"\n'
        for index in range(projects)
    ]
    path = tmp_path / "master.toml"
    path.write_text(
        "[master]\ndata_dir = 'data'\nopencode_command = 'true'\nauto_restart = false\n"
        "[voice]\nenabled = false\n" + "\n".join(rows),
        encoding="utf-8",
    )
    return path


async def wait_for_background_dispatch(app: MasterApplication) -> None:
    tasks = list(app._background_tasks.values())
    if tasks:
        await asyncio.gather(*tasks)


class MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


def route_task(app: MasterApplication, title: str) -> None:
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.TASK,
                    "project-0",
                    title=title,
                    description=title,
                    acceptance_criteria=("Implementation is verified",),
                ),
            ),
            confidence=0.9,
        )
    )


@pytest.mark.asyncio
async def test_router_failure_does_not_queue_from_keywords(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)

    await app.handle_input("implement audit logging")

    tasks = BacklogStore(config.data_dir / "backlogs").for_project("project-0").load()
    assert tasks == []
    assert any(item.category is NotificationCategory.FAILURE for item in app.notifications.history)


@pytest.mark.asyncio
async def test_referenced_input_preserves_stream_metadata_in_routing_context(
    tmp_path: Path,
) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    route_task(app, "Referenced task")
    reference = {
        "notification_id": "note-1",
        "project": "alpha",
        "message": "Please adjust this",
        "task_id": "task-1",
        "worker_id": "worker-1",
        "author": "Ada",
        "context_id": "task-1",
        "category": "decision",
        "level": "info",
        "created_at": "2026-08-15T00:00:00+00:00",
        "data": {"extra": "metadata"},
    }

    await app.submit_referenced_input("Do that", ReplyReference(**reference))
    envelope = await app.inputs.get_envelope()
    assert envelope.text == "Do that"
    assert envelope.reply_reference == reference
    await app.handle_input(envelope.text, envelope.id, envelope.source, envelope.reply_reference)

    snapshot = app.master_router.route.await_args.args[1]  # type: ignore[union-attr]
    assert snapshot["reply_reference"] == reference
    assert app.state.input_records[envelope.id].reply_reference == reference


@pytest.mark.asyncio
async def test_master_llm_composes_structured_task_and_preserves_request(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.TASK,
                    "project-0",
                    title="Add audit logging",
                    description="Persist administrative changes.",
                    acceptance_criteria=("Every change records its actor",),
                ),
            ),
            confidence=0.9,
        )
    )

    await app.handle_input("we need to know who changed each setting")

    task = app.backlogs.for_project("project-0").load()[0]
    assert task.title == "Add audit logging"
    assert "Every change records its actor" in task.description
    assert "Original request:\nwe need to know who changed each setting" in task.description


@pytest.mark.asyncio
async def test_master_llm_fans_out_tasks_to_multiple_projects(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(MasterIntent.TASK, "project-0", title="Update API"),
                MasterRoute(MasterIntent.TASK, "project-1", title="Update client"),
            ),
            confidence=0.9,
        )
    )

    await app.handle_input("update the API and client together")

    assert app.backlogs.for_project("project-0").load()[0].title == "Update API"
    assert app.backlogs.for_project("project-1").load()[0].title == "Update client"


@pytest.mark.asyncio
async def test_master_llm_answers_status_without_project_manager(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(answer="No tasks are active.", confidence=0.9)
    )

    await app.handle_input("what is currently running?")

    assert app.notifications.history[-1].message == "No tasks are active."


@pytest.mark.asyncio
async def test_master_answer_and_task_are_replayed_exactly_once(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.TASK,
                    "project-0",
                    title="Add audit logging",
                    description="Persist changes",
                    acceptance_criteria=("Changes include actors",),
                ),
            ),
            answer="I will queue this.",
            confidence=0.9,
        )
    )

    await app.handle_input("add auditing", "input-1", InputSource.INBOX)
    await app.handle_input("add auditing", "input-1", InputSource.INBOX)

    assert len(app.backlogs.for_project("project-0").load()) == 1
    answers = [
        item for item in app.notifications.history if item.message == "I will queue this."
    ]
    assert len(answers) == 1
    record = app.state.input_records["input-1"]
    assert record.answer_notification_id == answers[0].id
    assert record.route_effects[0]["status"] == "applied"


class SimulatedRouteCrash(BaseException):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [InputSource.TYPED, InputSource.VOICE])
async def test_interactive_task_crash_reconciles_from_envelope_identity(
    tmp_path: Path, source: InputSource
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    route_task(app, "Persist route identity")
    await app.inputs.put("persist route identity", source)
    envelope = await app.inputs.get_envelope()
    assert envelope.id.startswith(f"interactive-{source.value}-")

    dispatch = app._dispatch_master_route

    async def crash_after_task(*args: object, **kwargs: object) -> object:
        await dispatch(*args, **kwargs)  # type: ignore[arg-type]
        raise SimulatedRouteCrash

    app._dispatch_master_route = crash_after_task  # type: ignore[method-assign]
    with pytest.raises(SimulatedRouteCrash):
        await app.handle_input(envelope.text, envelope.id, envelope.source)

    effect_id = f"{envelope.id}:route:0"
    expected_task_id = app._route_task_id(envelope.id, 0, effect_id)
    assert app.store.load().input_records[envelope.id].route_effects[0]["status"] == (
        "applying"
    )

    restored = MasterApplication(config)
    await restored._reconcile_route_effects()
    await restored.handle_input(envelope.text, envelope.id, envelope.source)

    tasks = restored.backlogs.for_project("project-0").load()
    assert [task.id for task in tasks] == [expected_task_id]
    record = restored.state.input_records[envelope.id]
    assert record.status is InputStatus.ROUTED
    assert record.route_effects[0]["status"] == "applied"


@pytest.mark.asyncio
async def test_pending_answer_crash_reconciles_by_effect_id(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    pending = PendingInput(
        id="pending-control",
        kind=PendingInputKind.CONTROL_CONFIRMATION,
        status=PendingInputStatus.OPEN,
        prompt="Confirm?",
        options=(
            {"key": "confirm", "label": "Confirm"},
            {"key": "cancel", "label": "Cancel"},
        ),
        allows_free_text=False,
    )
    app.state.pending_inputs[pending.id] = pending
    await app.notifications.publish(pending.to_notification())
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            routes=(
                MasterRoute(
                    MasterIntent.PENDING_INPUT_ANSWER,
                    pending_id=pending.id,
                    message="cancel",
                ),
            )
        )
    )
    answer = app._answer_pending_input

    async def crash_after_answer(*args: object, **kwargs: object) -> None:
        await answer(*args, **kwargs)  # type: ignore[arg-type]
        raise SimulatedRouteCrash

    app._answer_pending_input = crash_after_answer  # type: ignore[method-assign]
    with pytest.raises(SimulatedRouteCrash):
        await app.handle_input("cancel it", "pending-answer-input", InputSource.TYPED)

    effect_id = "pending-answer-input:route:0"
    persisted = app.store.load()
    assert persisted.pending_inputs[pending.id].resolution_effect_id == effect_id
    assert persisted.input_records["pending-answer-input"].route_effects[0]["status"] == (
        "applying"
    )

    restored = MasterApplication(config)
    await restored._reconcile_route_effects()
    await restored.handle_input("cancel it", "pending-answer-input", InputSource.TYPED)

    record = restored.state.input_records["pending-answer-input"]
    assert record.status is InputStatus.ROUTED
    assert record.route_effects[0]["status"] == "applied"
    assert restored.state.pending_inputs[pending.id].status is PendingInputStatus.RESOLVED


async def leave_project_message_applying(app: MasterApplication) -> None:
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.PROJECT_MESSAGE,
                    "project-0",
                    message="Inspect the current design",
                ),
            ),
            confidence=0.9,
        )
    )
    manager = app.managers.get("project-0")
    manager.forward = AsyncMock(return_value={})  # type: ignore[method-assign]
    dispatch = app._dispatch_master_route

    async def crash_after_delivery(*args: object, **kwargs: object) -> object:
        await dispatch(*args, **kwargs)  # type: ignore[arg-type]
        raise SimulatedRouteCrash

    app._dispatch_master_route = crash_after_delivery  # type: ignore[method-assign]
    with pytest.raises(SimulatedRouteCrash):
        await app.handle_input("Inspect the current design", "input-1", InputSource.INBOX)
    persisted = app.store.load().input_records["input-1"].route_effects[0]
    assert persisted["id"] == "input-1:route:0"
    assert persisted["status"] == "applying"


@pytest.mark.asyncio
async def test_project_message_crash_reconciles_from_session_without_duplicate(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    await leave_project_message_applying(MasterApplication(config))
    app = MasterApplication(config)
    effect_id = "input-1:route:0"
    session = SessionRecord(
        "manager-record",
        SessionRole.MANAGER,
        "project-0",
        "http://example.test",
        1234,
        SessionStatus.IDLE,
        session_id="manager-session",
    )
    marker = f'<{ROUTE_EFFECT_TAG} id="{effect_id}" />'
    client = SimpleNamespace(
        messages=AsyncMock(
            return_value=[
                {
                    "info": {"role": "user", "id": "request-message"},
                    "parts": [{"type": "text", "text": marker}],
                },
                {
                    "info": {"role": "assistant", "id": "response-message"},
                    "parts": [{"type": "text", "text": '{"notification":"done"}'}],
                },
            ]
        )
    )
    manager = app.managers.get("project-0")
    manager.manager = SimpleNamespace(record=session, client=client)  # type: ignore[assignment]
    manager.forward = AsyncMock()  # type: ignore[method-assign]

    await app._reconcile_route_effects()
    await app.handle_input("Inspect the current design", "input-1", InputSource.INBOX)

    effect = app.state.input_records["input-1"].route_effects[0]
    assert effect["status"] == "applied"
    assert effect["result_reference"]["message_id"] == "response-message"
    manager.forward.assert_not_awaited()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_project_message_startup_replay_is_uncertain_without_delivery_proof(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    await leave_project_message_applying(MasterApplication(config))
    app = MasterApplication(config)
    manager = app.managers.get("project-0")
    manager.forward = AsyncMock()  # type: ignore[method-assign]

    await app._reconcile_route_effects()
    await app.handle_input("Inspect the current design", "input-1", InputSource.INBOX)

    record = app.state.input_records["input-1"]
    assert record.route_effects[0]["status"] == "uncertain"
    assert record.status.value == "failed"
    manager.forward.assert_not_awaited()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_very_low_confidence_voice_is_silently_ignored(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=RoutingError("routing confidence too low", confidence=0.01)
    )

    await app.handle_input("people talking in the background", source=InputSource.VOICE)

    assert app.notifications.history == ()
    assert app.notifications.pending == ()
    assert app.state.pending_route is None


@pytest.mark.asyncio
async def test_low_confidence_typed_input_does_not_create_pending_or_mutate(
    tmp_path: Path,
) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=RoutingError("routing confidence too low", confidence=0.3)
    )

    await app.handle_input("first incomplete request")
    await app.handle_input("second incomplete request")

    assert app.notifications.pending == ()
    assert app.state.pending_route is None
    assert app.backlogs.for_project("project-0").load() == []
    assert sum(
        item.category is NotificationCategory.FAILURE for item in app.notifications.history
    ) == 2


@pytest.mark.asyncio
async def test_ambiguous_voice_failure_does_not_create_pending_input(
    tmp_path: Path,
) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=RoutingError("routing confidence too low", confidence=0.49)
    )

    await app.handle_input("maybe change that", source=InputSource.VOICE)
    await app.handle_input("change the other thing", source=InputSource.VOICE)

    assert app.notifications.pending == ()
    assert app.state.pending_route is None


@pytest.mark.asyncio
async def test_actionable_voice_is_rendered_before_its_task_status(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (MasterRoute(MasterIntent.TASK, "project-0", title="Update footer"),),
            confidence=0.9,
        )
    )

    app._set_voice_draft("update the footer", VoiceDraftStatus.PAUSED)
    await app.submit_voice_draft()
    envelope = await app.inputs.get_envelope()
    await app.handle_input(envelope.text, source=envelope.source)

    messages = [item.message for item in app.notifications.history]
    assert messages[:2] == [
        "update the footer",
        f"queued {app.backlogs.for_project('project-0').load()[0].id}: Update footer",
    ]


@pytest.mark.asyncio
async def test_automatic_voice_submission_consumes_active_reply_reference(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    reference = ReplyReference(
        notification_id="note-1",
        project="project-0",
        message="Adjust this",
        task_id="task-1",
        worker_id="worker-1",
        author="Ada",
        context_id="task-1",
        category="decision",
        level="info",
        created_at="2026-08-15T00:00:00+00:00",
        data={"extra": "metadata"},
    )
    app.set_reply_reference(reference)
    app._set_voice_draft("Do that", VoiceDraftStatus.PAUSED)

    await app.submit_voice_draft()

    envelope = await app.inputs.get_envelope()
    assert envelope.reply_reference == reference.to_dict()
    assert app.reply_reference is None


@pytest.mark.asyncio
async def test_voice_recording_preference_survives_capture_shutdown_and_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    monkeypatch.setattr("master.core.loop.shutil.which", lambda _: "/usr/bin/voice")

    await app.set_voice_enabled(True)
    await app.set_voice_enabled(False, notify=False, persist=False)
    restored = MasterApplication(config)

    assert app.state.voice_enabled is True
    assert restored._voice_preference is True


def test_application_restores_stream_session_state(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)

    app._save_stream_position(17.0, False)
    restored = MasterApplication(config)

    assert restored.state.stream_position == 17.0
    assert restored.state.stream_at_end is False


def test_explicit_voice_override_wins_without_erasing_preference(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    state = StateStore(config.data_dir / "state")
    state.save(RuntimeState(voice_enabled=True))

    app = MasterApplication(config, voice_override=False)

    assert app._voice_preference is False
    assert app.state.voice_enabled is True


@pytest.mark.asyncio
async def test_voice_feedback_fragments_are_coalesced_before_replanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("master.core.loop.VOICE_FEEDBACK_SETTLE_SECONDS", 0.02)
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Register project")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    app.state.add_active_task("project-0", task.id)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda text, *_args, **_kwargs: MasterDecision(
            (
                MasterRoute(
                    MasterIntent.FEEDBACK,
                    "project-0",
                    task_id=task.id,
                    message=text,
                ),
            ),
            confidence=0.9,
        )
    )

    async def preempt(project: str, task_id: str) -> None:
        app.state.remove_active_task(project, task_id)
        if backlog.get(task_id).state is TaskState.STARTED:
            backlog.transition(task_id, TaskState.QUEUED)

    app._preempt_task = AsyncMock(side_effect=preempt)  # type: ignore[method-assign]

    fragments = [
        "it is present in my home folder slash work",
        "do not create a duplicate; use the existing project",
        "create a worktree if isolation is needed",
    ]
    for fragment in fragments:
        await app.handle_input(fragment, source=InputSource.VOICE)

    assert backlog.get(task.id).feedback == ()
    assert app._has_pending_voice_feedback("project-0", task.id)
    app._preempt_task.assert_awaited_once_with("project-0", task.id)

    await asyncio.sleep(0.05)

    feedback = backlog.get(task.id).feedback
    assert len(feedback) == 1
    assert feedback[0].text == " ".join(fragments)
    assert not app._has_pending_voice_feedback("project-0", task.id)
    accepted = [
        item
        for item in app.notifications.history
        if item.message == f"Feedback accepted: {task.title}"
    ]
    assert len(accepted) == 1


@pytest.mark.asyncio
async def test_buffered_voice_feedback_blocks_recovered_execution(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Recover task")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    app.state.add_active_task("project-0", task.id)
    app._voice_feedback_buffers[("project-0", task.id)] = ["new direction"]
    app.save_state()

    restored = MasterApplication(config)
    manager = restored.managers.get("project-0")
    manager.execute = AsyncMock()  # type: ignore[method-assign]

    runner = asyncio.create_task(restored._backlog_loop())
    await asyncio.sleep(0.05)
    runner.cancel()
    await asyncio.gather(runner, return_exceptions=True)

    manager.execute.assert_not_awaited()
    assert restored._voice_feedback_buffers[("project-0", task.id)] == ["new direction"]
    assert ("project-0", task.id) in restored._recover_tasks


@pytest.mark.asyncio
async def test_voice_no_action_is_not_rendered_or_dispatched(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision((MasterRoute(MasterIntent.NO_ACTION),), confidence=0.9)
    )

    await app.handle_input("this is a cat tree", source=InputSource.VOICE)

    assert app.notifications.history == ()
    assert app.backlogs.for_project("project-0").load() == []


@pytest.mark.asyncio
async def test_natural_language_destructive_control_requires_explicit_command(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    backlog.add(Task.create("Keep me"))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (MasterRoute(MasterIntent.CONTROL, control="clear_tasks"),),
            confidence=0.9,
        )
    )

    await app.handle_input("clear all tasks")

    assert len(backlog.load()) == 1
    assert "/clear-tasks" in app.notifications.history[-1].message


@pytest.mark.asyncio
async def test_bare_quit_requires_explicit_command(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (MasterRoute(MasterIntent.CONTROL, control="quit"),),
            confidence=0.9,
        )
    )

    await app.handle_input("quit")

    assert not app.stop_event.is_set()
    assert "/quit" in app.notifications.history[-1].message


@pytest.mark.asyncio
async def test_control_confirmation_uses_exact_pending_id_and_slash_handler(
    tmp_path: Path,
) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (MasterRoute(MasterIntent.CONTROL, control="clear_tasks"),), confidence=0.9
        )
    )
    app.clear_manager_tasks = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("clear all tasks")
    pending = next(iter(app.state.pending_inputs.values()))
    assert pending.context_id == "/clear-tasks"

    await app.handle_input(f"/answer {pending.id} confirm")

    app.clear_manager_tasks.assert_awaited_once()
    assert app.state.pending_inputs[pending.id].status.value == "resolved"


def test_master_context_hooks_extend_authoritative_snapshot(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.register_master_context(lambda: {"deployment": {"state": "healthy"}})

    snapshot = app._routing_snapshot()

    assert snapshot["extensions"] == {"deployment": {"state": "healthy"}}
    assert snapshot["schema_version"] == 1


@pytest.mark.asyncio
async def test_application_records_meta_feedback(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (MasterRoute(MasterIntent.META, message="the system sends too many notifications"),),
            confidence=0.9,
        )
    )

    await app.handle_input("the system sends too many notifications")

    assert "too many notifications" in app.meta_learning.prompt()


@pytest.mark.asyncio
async def test_application_requests_project_for_ambiguous_input(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            clarification=MasterClarification(
                "Which project should receive this input?",
                candidate_projects=("project-0", "project-1"),
            ),
            confidence=0.4,
        )
    )

    await app.handle_input("looks fine")

    assert app.notifications.pending[0].needs_input


@pytest.mark.asyncio
async def test_application_persists_ambiguous_and_pending_input(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            clarification=MasterClarification(
                "Which project should receive this input?",
                candidate_projects=("project-0", "project-1"),
            ),
            confidence=0.4,
        )
    )

    await app.handle_input("looks fine")
    restored = MasterApplication(config)

    assert restored.state.pending_route is not None
    assert restored.state.pending_route.request == "looks fine"
    assert restored.notifications.pending[0].message == "Which project should receive this input?"


@pytest.mark.asyncio
async def test_application_routes_answer_to_waiting_task(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Choose storage")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    app.state.add_active_task("project-0", task.id)
    app.state.add_waiting_task("project-0", task.id)
    pending = Notification(
        "project-0", "Which database?", NotificationLevel.INPUT, True, context_id=task.id
    )
    await app.notifications.publish(pending)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.PENDING_INPUT_ANSWER,
                    pending_id=pending.pending_id,
                    message="use SQLite",
                ),
            ),
            confidence=0.9,
        )
    )
    manager = app.managers.get("project-0")
    manager.resume_waiting = AsyncMock()  # type: ignore[method-assign]
    manager.schedule = AsyncMock(  # type: ignore[method-assign]
        return_value=ScheduleDecision(ScheduleAction.QUEUE)
    )

    await app.handle_input("project-0 use SQLite")

    manager.resume_waiting.assert_awaited_once()
    assert manager.resume_waiting.await_args.args[0] == "use SQLite"
    assert app.notifications.pending == ()


@pytest.mark.asyncio
async def test_waiting_answer_keeps_a_new_follow_up_question(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Choose storage")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    app.state.add_active_task("project-0", task.id)
    app.state.add_waiting_task("project-0", task.id)
    original = Notification(
        "project-0",
        "Which database?",
        NotificationLevel.INPUT,
        True,
        context_id=task.id,
    )
    await app.notifications.publish(original)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.PENDING_INPUT_ANSWER,
                    pending_id=original.pending_id,
                    message="use SQLite",
                ),
            ),
            confidence=0.9,
        )
    )
    follow_up = Notification(
        "project-0",
        "Which SQLite mode?",
        NotificationLevel.INPUT,
        True,
        context_id=task.id,
    )

    async def resume(*_: object) -> None:
        await app.notifications.publish(follow_up)

    app.managers.get("project-0").resume_waiting = AsyncMock(  # type: ignore[method-assign]
        side_effect=resume
    )

    await app.handle_input("use SQLite")

    assert app.notifications.pending == (follow_up,)


@pytest.mark.asyncio
async def test_failed_waiting_answer_keeps_pending_question(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Choose storage")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    app.state.add_active_task("project-0", task.id)
    app.state.add_waiting_task("project-0", task.id)
    pending = Notification(
        "project-0", "Which database?", NotificationLevel.INPUT, True, context_id=task.id
    )
    await app.notifications.publish(pending)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.PENDING_INPUT_ANSWER,
                    pending_id=pending.pending_id,
                    message="use SQLite",
                ),
            ),
            confidence=0.9,
        )
    )
    manager = app.managers.get("project-0")
    manager.resume_waiting = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("manager unavailable")
    )

    await app.handle_input("project-0 use SQLite")

    assert app.notifications.pending == (pending,)


@pytest.mark.asyncio
async def test_feedback_preempting_waiting_task_resolves_its_question(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    backlog = app.backlogs.for_project("project-0")
    waiting = Task.create("Waiting task")
    backlog.add(waiting)
    backlog.transition(waiting.id, TaskState.STARTED)
    app.state.add_active_task("project-0", waiting.id)
    app.state.add_waiting_task("project-0", waiting.id)
    pending = Notification(
        "project-0",
        "Choose an option",
        NotificationLevel.INPUT,
        True,
        context_id=waiting.id,
    )
    await app.notifications.publish(pending)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.FEEDBACK,
                    "project-0",
                    task_id=waiting.id,
                    message="use the local database",
                ),
            ),
            confidence=0.9,
        )
    )
    manager = app.managers.get("project-0")
    manager.preempt_waiting = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("use the local database")

    manager.preempt_waiting.assert_awaited_once()
    assert app.notifications.pending == ()


@pytest.mark.asyncio
async def test_waiting_answer_resolves_project_prompt_not_newer_master_prompt(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Choose storage")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    app.state.add_active_task("project-0", task.id)
    app.state.add_waiting_task("project-0", task.id)
    project_pending = Notification(
        "project-0", "Which database?", NotificationLevel.INPUT, True, context_id=task.id
    )
    master_pending = Notification("master", "Restart now?", NotificationLevel.INPUT, True)
    await app.notifications.publish(project_pending)
    await app.notifications.publish(master_pending)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.PENDING_INPUT_ANSWER,
                    pending_id=project_pending.pending_id,
                    message="use SQLite",
                ),
            ),
            confidence=0.9,
        )
    )
    manager = app.managers.get("project-0")
    manager.resume_waiting = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("project-0 use SQLite")

    assert app.notifications.pending == (master_pending,)


@pytest.mark.asyncio
async def test_explicit_new_task_is_queued_while_another_waits(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    waiting = Task.create("Choose storage")
    backlog.add(waiting)
    backlog.transition(waiting.id, TaskState.STARTED)
    app.state.add_active_task("project-0", waiting.id)
    app.state.add_waiting_task("project-0", waiting.id)
    manager = app.managers.get("project-0")
    manager.resume_waiting = AsyncMock()  # type: ignore[method-assign]
    manager.schedule = AsyncMock(  # type: ignore[method-assign]
        return_value=ScheduleDecision(ScheduleAction.QUEUE)
    )
    route_task(app, "implement audit logging")

    await app.handle_input("project-0 implement audit logging")
    await wait_for_background_dispatch(app)

    manager.resume_waiting.assert_not_awaited()
    manager.schedule.assert_awaited_once()
    assert [task.state for task in backlog.load()] == [TaskState.STARTED, TaskState.QUEUED]


def test_waiting_task_is_not_scheduled_for_restart_recovery(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    state = RuntimeState(
        active_tasks={"project-0": ["task-1"]},
        waiting_tasks={"project-0": ["task-1"]},
    )
    StateStore(config.data_dir / "state").save(state)

    app = MasterApplication(config)

    assert app._recover_tasks == set()


def test_started_task_without_runtime_state_is_reconciled(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    backlog = BacklogStore(config.data_dir / "backlogs").for_project("project-0")
    task = Task.create("Interrupted work")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    app = MasterApplication(config)

    app._reconcile_task_state()

    assert app.state.active_tasks == {"project-0": [task.id]}
    assert app._recover_tasks == {("project-0", task.id)}


def test_all_started_tasks_are_preserved_for_restart_recovery(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    backlog = BacklogStore(config.data_dir / "backlogs").for_project("project-0")
    first = Task.create("Interrupted first task")
    second = Task.create("Interrupted second task")
    backlog.add(first)
    backlog.add(second)
    backlog.transition(first.id, TaskState.STARTED)
    backlog.transition(second.id, TaskState.STARTED)
    app = MasterApplication(config)

    app._reconcile_task_state()

    assert set(app.state.active_tasks["project-0"]) == {first.id, second.id}
    assert app._recover_tasks == {
        ("project-0", first.id),
        ("project-0", second.id),
    }
    assert [task.state for task in backlog.load()] == [TaskState.STARTED, TaskState.STARTED]


def test_startup_removes_legacy_failed_tasks_from_all_projects(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    for project in ("project-0", "project-1"):
        backlog = BacklogStore(config.data_dir / "backlogs").for_project(project)
        failed = Task.create("Legacy failure", source=TaskSource.MANAGER)
        backlog.add(failed)
        backlog.transition(failed.id, TaskState.STARTED)
        backlog.transition(failed.id, TaskState.FAILED)
    app = MasterApplication(config)

    app._initialize_data()

    assert all(
        app.backlogs.for_project(project).load() == []
        for project in ("project-0", "project-1")
    )


@pytest.mark.asyncio
async def test_application_surfaces_background_loop_failure(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)

    async def fail() -> None:
        raise RuntimeError("input loop failed")

    app._input_loop = fail  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="input loop failed"):
        await asyncio.wait_for(app.run(interactive=False), 2)


@pytest.mark.asyncio
async def test_manager_can_queue_new_task_without_preempting_active_work(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    active = Task.create("Existing task")
    backlog.add(active)
    backlog.transition(active.id, TaskState.STARTED)
    app.state.add_active_task("project-0", active.id)
    started = asyncio.Event()

    async def running() -> None:
        started.set()
        await asyncio.Event().wait()

    execution = asyncio.create_task(running())
    key = ("project-0", active.id)
    app._execution_tasks[key] = execution
    app._running_tasks.add(key)
    manager = app.managers.get("project-0")
    manager.schedule = AsyncMock(  # type: ignore[method-assign]
        return_value=ScheduleDecision(ScheduleAction.QUEUE, reason="finish current work")
    )
    route_task(app, "implement audit logging")
    await started.wait()

    try:
        await app.handle_input("implement audit logging")
        await wait_for_background_dispatch(app)

        assert not execution.cancelled()
        tasks = backlog.load()
        assert [task.state for task in tasks] == [TaskState.STARTED, TaskState.QUEUED]
        manager.schedule.assert_awaited_once()
        assert app.state.parallel_tasks == {}
    finally:
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)


@pytest.mark.asyncio
async def test_slow_manager_scheduling_does_not_block_task_ingress(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    route_task(app, "implement audit logging")
    backlog = app.backlogs.for_project("project-0")
    active = Task.create("Existing task")
    backlog.add(active)
    backlog.transition(active.id, TaskState.STARTED)
    app.state.add_active_task("project-0", active.id)
    release = asyncio.Event()

    async def slow_schedule(_: Task, __: list[Task]) -> ScheduleDecision:
        await release.wait()
        return ScheduleDecision(ScheduleAction.QUEUE)

    manager = app.managers.get("project-0")
    manager.schedule = AsyncMock(side_effect=slow_schedule)  # type: ignore[method-assign]

    await asyncio.wait_for(app.handle_input("implement audit logging"), 0.2)

    created = backlog.load()[-1]
    assert app.state.pending_schedules == {"project-0": [created.id]}
    assert app._background_tasks

    release.set()
    await wait_for_background_dispatch(app)
    assert app.state.pending_schedules == {}


@pytest.mark.asyncio
async def test_failed_background_scheduling_retries_without_restart(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    backlog = app.backlogs.for_project("project-0")
    active = Task.create("Existing task")
    backlog.add(active)
    backlog.transition(active.id, TaskState.STARTED)
    app.state.add_active_task("project-0", active.id)
    manager = app.managers.get("project-0")
    manager.schedule = AsyncMock(  # type: ignore[method-assign]
        side_effect=[RuntimeError("temporary outage"), ScheduleDecision(ScheduleAction.QUEUE)]
    )
    route_task(app, "implement audit logging")

    await app.handle_input("implement audit logging")
    await wait_for_background_dispatch(app)
    created = backlog.load()[-1]
    key = ("schedule", "project-0", created.id)
    assert app.state.pending_schedules == {"project-0": [created.id]}

    app._schedule_retry_at[key] = 0
    app._start_background_schedule("project-0", created)
    await wait_for_background_dispatch(app)

    assert manager.schedule.await_count == 2
    assert app.state.pending_schedules == {}


@pytest.mark.asyncio
async def test_manager_can_interrupt_selected_task_for_new_work(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    active = Task.create("Existing task")
    backlog.add(active)
    backlog.transition(active.id, TaskState.STARTED)
    app.state.add_active_task("project-0", active.id)
    manager = app.managers.get("project-0")
    manager.schedule = AsyncMock(  # type: ignore[method-assign]
        return_value=ScheduleDecision(
            ScheduleAction.INTERRUPT, (active.id,), "new task invalidates it"
        )
    )
    app._preempt_task = AsyncMock()  # type: ignore[method-assign]
    route_task(app, "implement replacement")

    await app.handle_input("implement replacement")
    await wait_for_background_dispatch(app)

    created = backlog.load()[-1]
    app._preempt_task.assert_awaited_once_with("project-0", active.id)
    assert app.state.parallel_tasks == {"project-0": [created.id]}


@pytest.mark.asyncio
async def test_manager_can_authorize_parallel_task(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    active = Task.create("Existing task")
    backlog.add(active)
    backlog.transition(active.id, TaskState.STARTED)
    app.state.add_active_task("project-0", active.id)
    manager = app.managers.get("project-0")
    manager.schedule = AsyncMock(  # type: ignore[method-assign]
        return_value=ScheduleDecision(ScheduleAction.PARALLEL, reason="independent")
    )
    route_task(app, "implement audit logging")

    await app.handle_input("implement audit logging")
    await wait_for_background_dispatch(app)

    created = backlog.load()[-1]
    assert app.state.parallel_tasks == {"project-0": [created.id]}


@pytest.mark.asyncio
async def test_backlog_starts_authorized_task_alongside_active_work(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    active = Task.create("Existing task")
    parallel = Task.create("Independent task")
    backlog.add(active)
    backlog.add(parallel)
    backlog.transition(active.id, TaskState.STARTED)
    app.state.add_active_task("project-0", active.id)
    app.state.allow_parallel_task("project-0", parallel.id)
    app._running_tasks.add(("project-0", active.id))
    started = asyncio.Event()
    finish = asyncio.Event()

    async def execute(task: Task, _: object) -> None:
        assert task.id == parallel.id
        started.set()
        await finish.wait()

    manager = app.managers.get("project-0")
    manager.start_planning = AsyncMock()  # type: ignore[method-assign]
    manager.plan_ready = lambda _: True  # type: ignore[method-assign]
    manager.execute = AsyncMock(side_effect=execute)  # type: ignore[method-assign]
    runner = asyncio.create_task(app._backlog_loop())
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert ("project-0", parallel.id) in app._running_tasks
        assert app.state.parallel_tasks == {}
    finally:
        finish.set()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)


@pytest.mark.asyncio
async def test_backlog_fills_four_slots_and_starts_fifth_after_completion(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    object.__setattr__(config, "backlog_poll_interval", 0.01)
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    tasks = [Task.create(f"Task {index}") for index in range(1, 6)]
    for task in tasks:
        backlog.add(task)
        app.state.allow_parallel_task("project-0", task.id)
    releases = {task.id: asyncio.Event() for task in tasks}
    four_started = asyncio.Event()
    fifth_started = asyncio.Event()
    active = 0
    maximum = 0

    async def execute(task: Task, _: object) -> None:
        nonlocal active, maximum
        backlog.transition(task.id, TaskState.STARTED)
        active += 1
        maximum = max(maximum, active)
        if active == 4:
            four_started.set()
        if task.id == tasks[4].id:
            fifth_started.set()
        await releases[task.id].wait()
        active -= 1
        outcome = TaskState.FAILED if task.id == tasks[2].id else TaskState.DONE
        backlog.transition(task.id, outcome)

    manager = app.managers.get("project-0")
    manager.start_planning = AsyncMock()  # type: ignore[method-assign]
    manager.plan_ready = lambda _: True  # type: ignore[method-assign]
    manager.execute = AsyncMock(side_effect=execute)  # type: ignore[method-assign]
    runner = asyncio.create_task(app._backlog_loop())
    try:
        await asyncio.wait_for(four_started.wait(), 1)

        assert maximum == 4
        assert backlog.get(tasks[4].id).state is TaskState.QUEUED
        assert ("project-0", tasks[4].id) not in app._running_tasks

        releases[tasks[0].id].set()
        await asyncio.wait_for(fifth_started.wait(), 1)

        assert backlog.get(tasks[0].id).state is TaskState.DONE
        assert backlog.get(tasks[4].id).state is TaskState.STARTED
        assert len(app._running_tasks) == 4

        for task in tasks[1:]:
            releases[task.id].set()
        await asyncio.wait_for(asyncio.gather(*list(app._execution_tasks.values())), 1)

        assert backlog.get(tasks[2].id).state is TaskState.FAILED
        assert all(
            backlog.get(task.id).state is TaskState.DONE
            for task in (tasks[0], tasks[1], tasks[3], tasks[4])
        )
        assert maximum == 4
    finally:
        for release in releases.values():
            release.set()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)


@pytest.mark.asyncio
async def test_interrupted_task_does_not_restart_before_prioritized_replacement(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    interrupted = Task.create("Old interrupted task")
    replacement = Task.create("New replacement task")
    backlog.add(interrupted)
    backlog.add(replacement)
    app.state.allow_parallel_task("project-0", replacement.id)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def execute(task: Task, _: object) -> None:
        assert task.id == replacement.id
        started.set()
        await finish.wait()

    manager = app.managers.get("project-0")
    manager.start_planning = AsyncMock()  # type: ignore[method-assign]
    manager.plan_ready = lambda _: True  # type: ignore[method-assign]
    manager.execute = AsyncMock(side_effect=execute)  # type: ignore[method-assign]
    runner = asyncio.create_task(app._backlog_loop())
    try:
        await asyncio.wait_for(started.wait(), 1)
    finally:
        finish.set()
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)


@pytest.mark.asyncio
async def test_feedback_attaches_to_exact_router_target(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Improve the task queue panel")
    backlog.add(task)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.FEEDBACK,
                    "project-0",
                    task_id=task.id,
                    message="instead show worker status inline",
                ),
            ),
            confidence=0.9,
        )
    )

    await app.handle_input("instead show worker status inline")

    feedback = backlog.get(task.id).feedback
    assert len(feedback) == 1
    assert feedback[0].text == "instead show worker status inline"
    assert feedback[0].status is FeedbackStatus.MANAGER
    assert any(
        "Feedback accepted:" in item.message for item in app.notifications.history
    )


@pytest.mark.asyncio
async def test_clear_tasks_cancels_work_and_empties_all_manager_queues(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)
    for project in ("project-0", "project-1"):
        app.backlogs.for_project(project).add(Task.create(f"Task for {project}"))
        app.state.add_active_task(project, "stale-task")
    app._cancel_project_tasks = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("/clear-tasks")

    assert all(
        not app.backlogs.for_project(project).load() for project in ("project-0", "project-1")
    )
    assert app.state.active_tasks == {}
    assert app.state.waiting_tasks == {}
    assert app._cancel_project_tasks.await_count == 2
    assert all(manager.phase == "idle" for manager in app.managers.managers.values())
    assert app.notifications.history[-1].message == "cleared 2 tasks from manager queues"


@pytest.mark.asyncio
async def test_clear_clears_stream_and_pending_input(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    pending = Notification("master", "Which project?", needs_input=True)
    await app.notifications.publish(Notification("master", "Previous response"))
    await app.notifications.publish(pending)
    app.master_router.clear = AsyncMock()  # type: ignore[method-assign]
    app.master_router.route = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("/clear")

    assert app.notifications.history == ()
    assert app.notifications.pending == ()
    app.master_router.clear.assert_awaited_once_with()
    app.master_router.route.assert_not_awaited()
    assert app.state.stream_hidden_before is not None

    restored = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    assert restored.notifications.history == ()
    assert restored.notifications.pending == ()


@pytest.mark.asyncio
async def test_clear_stream_is_presentation_only(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    pending = Notification("master", "Which project?", needs_input=True)
    await app.notifications.publish(Notification("master", "Previous response"))
    await app.notifications.publish(pending)
    app.master_router.clear = AsyncMock()  # type: ignore[method-assign]
    app.master_router.route = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("/clear-stream")

    assert app.notifications.history == ()
    assert app.notifications.pending == (pending,)
    app.master_router.clear.assert_not_awaited()
    app.master_router.route.assert_not_awaited()
    assert app.state.stream_hidden_before is not None
    assert len(app.notifications.history_path.read_text(encoding="utf-8").splitlines()) == 2


@pytest.mark.asyncio
async def test_status_and_stream_task_controls_are_deterministic_and_persisted(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    app.master_router.route = AsyncMock()  # type: ignore[method-assign]
    task = Task.create("Visible status task")
    app.backlogs.for_project("project-0").add(task)

    await app.handle_input("/status project-0")
    await app.handle_input("/stream tasks on")

    assert "project-0: manager" in app.notifications.history[-2].message
    assert app.notifications.history[-2].category is NotificationCategory.MASTER_ANSWER
    assert app.show_task_updates() is True
    assert StateStore(config.data_dir / "state").load().stream_show_task_updates is True
    app.master_router.route.assert_not_awaited()

    restored = MasterApplication(config)
    assert restored.show_task_updates() is True


@pytest.mark.asyncio
async def test_clear_resets_router_and_clears_stream(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.clear = AsyncMock()  # type: ignore[method-assign]
    app.master_router.route = AsyncMock()  # type: ignore[method-assign]
    await app.notifications.publish(Notification("master", "old message"))

    await app.handle_input("/clear")

    app.master_router.clear.assert_awaited_once_with()
    app.master_router.route.assert_not_awaited()
    assert app.notifications.history == ()
    assert app.state.stream_hidden_before is not None


@pytest.mark.asyncio
async def test_voice_clear_invokes_clear_without_routing(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.clear = AsyncMock()  # type: ignore[method-assign]
    app.master_router.route = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("/clear", source=InputSource.VOICE)

    app.master_router.clear.assert_awaited_once_with()
    app.master_router.route.assert_not_awaited()
    assert app.state.stream_hidden_before is not None


@pytest.mark.asyncio
async def test_request_to_implement_clear_routes_as_task(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.clear = AsyncMock()  # type: ignore[method-assign]
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.TASK,
                    project="project-0",
                    title="Implement clear command",
                    description="Add support for the /clear command.",
                    acceptance_criteria=("The /clear command is supported.",),
                ),
            ),
            confidence=0.9,
        )
    )

    await app.handle_input("Implement /clear")

    app.master_router.clear.assert_not_awaited()
    assert app.backlogs.for_project("project-0").load()[0].title == "Implement clear command"


@pytest.mark.asyncio
async def test_command_c_clears_queued_and_active_tasks(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    queued = Task.create("Queued task")
    active = Task.create("Active task")
    backlog.add(queued)
    backlog.add(active)
    backlog.transition(active.id, TaskState.STARTED)
    app.state.add_active_task("project-0", active.id)
    app._cancel_project_tasks = AsyncMock()  # type: ignore[method-assign]

    async def ignore_voice(_: bool) -> None:
        pass

    submitted: list[str] = []

    async def submit(text: str) -> None:
        submitted.append(text)
        await app.handle_input(text)

    tui = MasterTUI(
        app.notifications,
        submit,
        ignore_voice,
        lambda: False,
        lambda: None,
    )

    async with tui.run_test(size=(100, 30)) as pilot:
        await pilot.press("super+c")
        await pilot.pause()

    assert submitted == ["/clear-tasks"]
    assert backlog.load() == []
    assert app.state.active_tasks == {}
    app._cancel_project_tasks.assert_awaited_once_with("project-0")
    assert app.notifications.history[-1].message == "cleared 2 tasks from manager queues"


@pytest.mark.asyncio
async def test_clear_waits_for_execution_cleanup_and_blocks_new_planners(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Active task")
    backlog.add(task)
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()

    async def execution() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup_started.set()
            await release_cleanup.wait()

    running = asyncio.create_task(execution())
    key = ("project-0", task.id)
    app._execution_tasks[key] = running
    app._running_tasks.add(key)
    manager = app.managers.get("project-0")
    manager.start_planning = AsyncMock()  # type: ignore[method-assign]

    clearing = asyncio.create_task(app.clear_manager_tasks())
    await asyncio.wait_for(cleanup_started.wait(), 1)
    backlog_runner = asyncio.create_task(app._backlog_loop())
    await asyncio.sleep(0.05)

    assert not clearing.done()
    manager.start_planning.assert_not_awaited()

    release_cleanup.set()
    await clearing
    backlog_runner.cancel()
    await asyncio.gather(backlog_runner, return_exceptions=True)
    assert backlog.load() == []
    assert key not in app._execution_tasks
    assert running.done()


@pytest.mark.asyncio
async def test_feedback_router_selects_one_of_multiple_tasks(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    queue_task = Task.create("Improve the task queue panel")
    voice_task = Task.create("Tune voice filtering")
    backlog.add(queue_task)
    backlog.add(voice_task)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.FEEDBACK,
                    "project-0",
                    task_id=queue_task.id,
                    message="instead make it more compact",
                ),
            ),
            confidence=0.9,
        )
    )

    await app.handle_input("instead make it more compact")

    assert backlog.get(queue_task.id).feedback[0].text == "instead make it more compact"
    assert backlog.get(voice_task.id).feedback == ()


@pytest.mark.asyncio
async def test_exact_feedback_target_works_after_restart(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    queue_task = Task.create("Improve the task queue panel")
    voice_task = Task.create("Tune voice filtering")
    backlog.add(queue_task)
    backlog.add(voice_task)
    restored = MasterApplication(config)
    restored.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.FEEDBACK,
                    "project-0",
                    task_id=queue_task.id,
                    message="instead make it more compact",
                ),
            ),
            confidence=0.9,
        )
    )
    await restored.handle_input("instead make it more compact")

    restored_backlog = restored.backlogs.for_project("project-0")
    assert restored_backlog.get(queue_task.id).feedback[0].text == ("instead make it more compact")
    assert restored_backlog.get(voice_task.id).feedback == ()


def test_manager_queue_snapshot_shows_all_managers_and_tasks(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)
    task = Task.create("Build transparent task queue")
    app.backlogs.for_project("project-0").add(task)

    queues = app.manager_queue_snapshot()

    assert [queue.project for queue in queues] == ["project-0", "project-1"]
    assert queues[0].tasks[0].title == task.title
    assert queues[1].tasks == ()


def test_manager_queue_snapshot_tracks_worker_progress_and_staleness(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Build transparent task queue")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    worker = SessionRecord(
        "worker-session",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1234,
        SessionStatus.BUSY,
        task_id=task.id,
        assignment="worker:1 → progress UI",
        token_count=1_234,
        last_activity_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
    )
    app.state.sessions[worker.id] = worker

    first = app.manager_queue_snapshot()[0].tasks[0].workers[0]

    assert first.id == worker.id
    assert first.assignment == "worker:1 → progress UI"
    assert first.state == "busy"
    assert first.token_count == 1_234
    assert first.stale is True

    worker.token_count = 1_500
    worker.last_activity_at = datetime.now(UTC).isoformat()
    updated = app.manager_queue_snapshot()[0].tasks[0].workers[0]

    assert updated.token_count == 1_500
    assert updated.stale is False

    stopped = SessionRecord(
        "stopped-worker",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1235,
        SessionStatus.STOPPED,
        task_id=task.id,
        started_at=(datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
    )
    app.state.sessions[stopped.id] = stopped

    workers = app.manager_queue_snapshot()[0].tasks[0].workers
    assert [item.id for item in workers] == [worker.id, stopped.id]


def test_manager_queue_snapshot_excludes_cached_worker_input_tokens(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Show cache-excluded task tokens")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    app.state.sessions["cached-worker"] = SessionRecord(
        "cached-worker",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1234,
        SessionStatus.BUSY,
        task_id=task.id,
        token_count=2_400,
        latest_cache_read_tokens=100,
        cache_read_token_count=1_000,
    )
    app.state.sessions["uncached-worker"] = SessionRecord(
        "uncached-worker",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1235,
        SessionStatus.IDLE,
        task_id=task.id,
        token_count=1_600,
    )

    queue_task = app.manager_queue_snapshot()[0].tasks[0]

    assert queue_task.token_count == 3_000


def test_manager_queue_snapshot_marks_manager_and_reviewed_worker(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Review worker result")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    worker = SessionRecord(
        "reviewed-worker",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1234,
        SessionStatus.IDLE,
        task_id=task.id,
        last_activity_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
    )
    app.state.sessions[worker.id] = worker
    app.managers.get("project-0")._set_activity(
        task.id, "reviewing", reviewing_worker_ids=(worker.id,)
    )

    queue = app.manager_queue_snapshot()[0]
    worker_view = queue.tasks[0].workers[0]

    assert queue.status == "reviewing"
    assert worker_view.state == "reviewing"
    assert worker_view.stale is False


def test_manager_queue_snapshot_clears_reviewed_worker_after_review(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Review worker result")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    worker = SessionRecord(
        "reviewed-worker",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1234,
        SessionStatus.IDLE,
        task_id=task.id,
        last_activity_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
    )
    app.state.sessions[worker.id] = worker
    manager = app.managers.get("project-0")
    manager._set_activity(task.id, "reviewing", reviewing_worker_ids=(worker.id,))
    manager._set_activity(task.id, "cleaning")

    queue = app.manager_queue_snapshot()[0]
    worker_view = queue.tasks[0].workers[0]

    assert queue.status == "cleaning"
    assert worker_view.state == "idle"
    assert worker_view.stale is True


def test_manager_queue_snapshot_leaves_unrelated_workers_unchanged_during_review(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Review worker result")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    reviewed = SessionRecord(
        "reviewed-worker",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1234,
        SessionStatus.IDLE,
        task_id=task.id,
    )
    unrelated = SessionRecord(
        "unrelated-worker",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1235,
        SessionStatus.BUSY,
        task_id=task.id,
    )
    app.state.sessions.update({reviewed.id: reviewed, unrelated.id: unrelated})
    app.managers.get("project-0")._set_activity(
        task.id, "reviewing", reviewing_worker_ids=(reviewed.id,)
    )

    workers = {worker.id: worker for worker in app.manager_queue_snapshot()[0].tasks[0].workers}

    assert workers[reviewed.id].state == "reviewing"
    assert workers[unrelated.id].state == "busy"


def test_manager_queue_snapshot_reviewing_state_overrides_worker_session_state(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Review worker result")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    worker = SessionRecord(
        "reviewed-worker",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1234,
        SessionStatus.BUSY,
        task_id=task.id,
        last_activity_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
    )
    app.state.sessions[worker.id] = worker
    app.managers.get("project-0")._set_activity(
        task.id, "reviewing", reviewing_worker_ids=(worker.id,)
    )

    worker_view = app.manager_queue_snapshot()[0].tasks[0].workers[0]

    assert worker_view.state == "reviewing"
    assert worker_view.stale is False


def test_manager_queue_snapshot_excludes_failures_but_keeps_completed(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    completed = Task.create("Completed")
    failed = Task.create("Failed")
    backlog.save(
        [
            completed.transition(TaskState.STARTED).transition(TaskState.DONE),
            failed.transition(TaskState.STARTED).transition(TaskState.FAILED),
        ]
    )

    tasks = app.manager_queue_snapshot()[0].tasks

    assert [task.title for task in tasks] == ["Completed"]


@pytest.mark.asyncio
async def test_worker_session_tail_uses_selected_workers_live_messages(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Inspect worker output")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    backlog.transition(task.id, TaskState.DONE)
    worker = SessionRecord(
        "worker-session",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1234,
        SessionStatus.IDLE,
        session_id="opencode-session",
        task_id=task.id,
    )
    client = SimpleNamespace(
        messages=AsyncMock(
            return_value=[
                {
                    "info": {"role": "assistant"},
                    "parts": [{"type": "text", "text": "implemented\nand verified"}],
                }
            ]
        )
    )
    app.state.sessions[worker.id] = worker
    app.registry.handles[worker.id] = SimpleNamespace(client=client)  # type: ignore[assignment]

    tail = await app.worker_session_tail(worker.id)

    assert tail.state == "completed"
    assert tail.text == "assistant: implemented\nand verified"
    client.messages.assert_awaited_once_with("opencode-session", limit=20, request_timeout=2)

    app.registry.handles.clear()
    worker.status = SessionStatus.STOPPED
    persisted = await app.worker_session_tail(worker.id)
    assert persisted.state == "completed"
    assert persisted.text == "assistant: implemented\nand verified"

    worker.status = SessionStatus.FAILED
    failed_session = await app.worker_session_tail(worker.id)
    assert failed_session.state == "failed"
    assert failed_session.text == "assistant: implemented\nand verified"

    failed_task = Task.create("Diagnose failure")
    backlog.add(failed_task)
    backlog.transition(failed_task.id, TaskState.STARTED)
    backlog.transition(failed_task.id, TaskState.FAILED)
    failed_worker = SessionRecord(
        "failed-task-worker",
        SessionRole.WORKER,
        "project-0",
        "http://example.test",
        1235,
        SessionStatus.STOPPED,
        task_id=failed_task.id,
        session_tail="assistant: failure details",
    )
    app.state.sessions[failed_worker.id] = failed_worker

    failed_tail = await app.worker_session_tail(failed_worker.id)
    assert failed_tail.state == "failed"
    assert failed_tail.text == "assistant: failure details"


@pytest.mark.asyncio
async def test_inbox_records_input_before_deleting_file(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    route_task(app, "implement inbox durability")
    path = enqueue_input(config, "implement inbox durability")
    runner = asyncio.create_task(app._inbox_loop())
    try:
        async with asyncio.timeout(2):
            while path.exists():
                await asyncio.sleep(0.01)
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)

    assert path.stem in app.state.processed_inputs
    restored = StateStore(config.data_dir / "state").load()
    assert path.stem in restored.processed_inputs
    assert app.backlogs.for_project("project-0").load()[0].title == "implement inbox durability"


@pytest.mark.asyncio
async def test_inbox_file_is_retained_when_router_is_unavailable(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("unavailable")
    )
    path = enqueue_input(config, "implement inbox durability")
    runner = asyncio.create_task(app._inbox_loop())
    try:
        async with asyncio.timeout(1):
            while not app.notifications.history:
                await asyncio.sleep(0.01)
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)

    assert path.exists()
    assert path.stem not in app.state.processed_inputs


@pytest.mark.asyncio
async def test_routing_retry_uses_capped_attempt_backoff_and_fails_after_three(
    tmp_path: Path,
) -> None:
    clock = MutableClock(datetime(2026, 8, 14, 12, tzinfo=UTC))
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)), clock=clock)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=TimeoutError("router timeout")
    )

    await app.handle_input("retry me", "retry-input", InputSource.INBOX)
    record = app.state.input_records["retry-input"]
    assert record.status is InputStatus.WAITING_RETRY
    assert record.attempts == 1
    assert record.retry_at == "2026-08-14T12:00:01+00:00"

    await app.handle_input("retry me", "retry-input", InputSource.INBOX)
    assert app.master_router.route.await_count == 1  # type: ignore[union-attr]

    clock.advance(1)
    await app.handle_input("retry me", "retry-input", InputSource.INBOX)
    assert record.status is InputStatus.WAITING_RETRY
    assert record.attempts == 2
    assert record.retry_at == "2026-08-14T12:00:03+00:00"

    clock.advance(2)
    await app.handle_input("retry me", "retry-input", InputSource.INBOX)
    assert record.status is InputStatus.FAILED
    assert record.attempts == 3
    assert record.retry_at is None
    assert record.error_kind == "router_unavailable"
    assert record.error
    assert app.master_router.route.await_count == 3  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_inbox_retry_resumes_from_persisted_retry_at_after_restart(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    clock = MutableClock(datetime(2026, 8, 14, 12, tzinfo=UTC))
    path = enqueue_input(config, "persist retry")
    app = MasterApplication(config, clock=clock)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("unavailable")
    )
    await app.handle_input("persist retry", path.stem, InputSource.INBOX)

    replacement = MasterApplication(config, clock=clock)
    route_task(replacement, "persist retry")
    runner = asyncio.create_task(replacement._inbox_loop())
    try:
        await asyncio.sleep(0.3)
        replacement.master_router.route.assert_not_awaited()  # type: ignore[union-attr]
        assert path.exists()
        clock.advance(1)
        async with asyncio.timeout(2):
            while path.exists():
                await asyncio.sleep(0.01)
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)

    record = replacement.state.input_records[path.stem]
    assert record.status is InputStatus.ROUTED
    assert record.attempts == 2
    assert record.retry_at is None
    replacement.master_router.route.assert_awaited_once()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_typed_retry_resumes_from_journal_after_restart(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    clock = MutableClock(datetime(2026, 8, 14, 12, tzinfo=UTC))
    app = MasterApplication(config, clock=clock)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("unavailable")
    )
    await app.handle_input("persist typed retry", "typed-retry", InputSource.TYPED)

    replacement = MasterApplication(config, clock=clock)
    route_task(replacement, "persist typed retry")
    runner = asyncio.create_task(replacement._input_retry_loop())
    try:
        await asyncio.sleep(0.3)
        replacement.master_router.route.assert_not_awaited()  # type: ignore[union-attr]
        clock.advance(1)
        async with asyncio.timeout(2):
            while replacement.state.input_records["typed-retry"].status is not InputStatus.ROUTED:
                await asyncio.sleep(0.01)
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)

    record = replacement.state.input_records["typed-retry"]
    assert record.attempts == 2
    replacement.master_router.route.assert_awaited_once()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_terminal_failed_inbox_record_is_not_retried(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    path = enqueue_input(config, "do not retry")
    app = MasterApplication(config)
    app.state.input_records[path.stem] = InputRecord(
        path.stem,
        InputSource.INBOX.value,
        "do not retry",
        InputStatus.FAILED,
        attempts=3,
        error_kind="router_unavailable",
        error="retry limit reached",
    )
    app.save_state()
    app.master_router.route = AsyncMock()  # type: ignore[method-assign]

    runner = asyncio.create_task(app._inbox_loop())
    try:
        async with asyncio.timeout(2):
            while path.exists():
                await asyncio.sleep(0.01)
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)

    app.master_router.route.assert_not_awaited()  # type: ignore[union-attr]
    failed = app.state.input_records[path.stem]
    assert failed.status is InputStatus.FAILED
    assert failed.text == "do not retry"


def test_input_retention_never_prunes_nonterminal_records(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.state.input_records = {
        f"terminal-{index}": InputRecord(
            f"terminal-{index}",
            InputSource.INBOX.value,
            "done",
            InputStatus.ROUTED,
            updated_at=f"2026-08-14T12:{index // 60:02d}:{index % 60:02d}+00:00",
        )
        for index in range(1001)
    }
    app.state.input_records["waiting"] = InputRecord(
        "waiting",
        InputSource.INBOX.value,
        "retry later",
        InputStatus.WAITING_RETRY,
        retry_at="2026-08-15T00:00:00+00:00",
        updated_at="2020-01-01T00:00:00+00:00",
    )

    app._prune_terminal_input_records()

    assert "waiting" in app.state.input_records
    assert len(app.state.input_records) == 1001


@pytest.mark.asyncio
async def test_replayed_inbox_task_is_idempotent(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    route_task(app, "implement inbox durability")

    await app.handle_input("implement inbox durability", "message-1")
    await app.handle_input("implement inbox durability", "message-1")

    tasks = app.backlogs.for_project("project-0").load()
    assert len(tasks) == 1
    assert tasks[0].id == "inbox-message-1"


@pytest.mark.asyncio
async def test_inbox_replay_after_answer_publication_does_not_duplicate_answer(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.TASK,
                    "project-0",
                    title="implement inbox durability",
                    description="Persist inbox effects",
                    acceptance_criteria=("The inbox effect is durable",),
                ),
            ),
            answer="I will queue this.",
            confidence=0.9,
        )
    )
    path = enqueue_input(config, "implement inbox durability")
    original_publish = app.notifications.publish

    async def crash_after_answer(notification: Notification) -> None:
        await original_publish(notification)
        if notification.category is NotificationCategory.MASTER_ANSWER:
            raise RuntimeError("simulated crash after answer publication")

    app.notifications.publish = crash_after_answer  # type: ignore[method-assign]
    runner = asyncio.create_task(app._inbox_loop())
    try:
        async with asyncio.timeout(2):
            while not any(
                "retained after processing error" in item.message
                for item in app.notifications.history
            ):
                await asyncio.sleep(0.01)
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)

    assert path.exists()
    persisted = StateStore(config.data_dir / "state").load()
    notification_id = persisted.input_records[path.stem].answer_notification_id
    assert notification_id is not None
    answers = [
        item for item in app.notifications.event_history if item.message == "I will queue this."
    ]
    assert [item.id for item in answers] == [notification_id]

    replacement = MasterApplication(config)
    replacement.master_router.route = AsyncMock()  # type: ignore[method-assign]
    replay = asyncio.create_task(replacement._inbox_loop())
    try:
        async with asyncio.timeout(2):
            while path.exists():
                await asyncio.sleep(0.01)
    finally:
        replay.cancel()
        await asyncio.gather(replay, return_exceptions=True)

    replacement.master_router.route.assert_not_awaited()  # type: ignore[union-attr]
    answers = [
        item
        for item in replacement.notifications.event_history
        if item.message == "I will queue this."
    ]
    assert [item.id for item in answers] == [notification_id]
    tasks = replacement.backlogs.for_project("project-0").load()
    assert [task.id for task in tasks] == [f"inbox-{path.stem}"]


def test_enqueue_input_is_atomic_json(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))

    destination = enqueue_input(config, "hello")

    assert destination.suffix == ".json"
    assert '"hello"' in destination.read_text(encoding="utf-8")
    assert not list(destination.parent.glob("*.tmp"))


def test_cli_doctor_and_backlog(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = config_file(tmp_path)
    monkeypatch.setattr("master.__main__._opencode_version", lambda _: (1, 18, 16))
    monkeypatch.setattr("master.__main__._opencode_capability_errors", lambda *_: [])

    assert main(["--config", str(config), "doctor"]) == 0
    assert main(["--config", str(config), "backlog", "add", "project-0", "Manual task"]) == 0
    task_id = capsys.readouterr().out.strip().splitlines()[-1]
    assert main(["--config", str(config), "backlog", "list", "project-0"]) == 0
    assert task_id in capsys.readouterr().out


def test_cli_doctor_rejects_old_opencode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = config_file(tmp_path)
    monkeypatch.setattr("master.__main__._opencode_version", lambda _: (1, 18, 15))

    assert main(["--config", str(config), "doctor"]) == 1
    assert "OpenCode >=1.18.16" in capsys.readouterr().out


def test_doctor_validates_advertised_opencode_capabilities() -> None:
    document = {
        "paths": {
            "/session/{sessionID}/message": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {"schema": {"properties": {"format": {}}}}
                        }
                    },
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {"schema": {"properties": {"info": {}}}}
                            }
                        }
                    },
                }
            }
        },
        "components": {
            "schemas": {
                "OutputFormatJsonSchema": {"properties": {"type": {"const": "json_schema"}}},
                "AssistantMessage": {
                    "properties": {
                        "structured": {},
                        "error": {"$ref": "#/components/schemas/StructuredOutputError"},
                    }
                },
                "Config": {
                    "properties": {
                        "compaction": {
                            "properties": {
                                "auto": {},
                                "prune": {},
                                "tail_turns": {},
                                "preserve_recent_tokens": {},
                                "reserved": {},
                            }
                        }
                    }
                },
            }
        },
    }

    assert _opencode_document_errors(document) == []
    del document["components"]["schemas"]["AssistantMessage"]["properties"]["structured"]
    assert _opencode_document_errors(document) == [
        "OpenCode server API does not advertise structured response metadata"
    ]


def test_cli_doctor_rejects_detached_base_without_configured_branch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test"], check=True)
    (tmp_path / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "initial"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "--detach", "-q"], check=True)
    config = config_file(tmp_path)
    monkeypatch.setattr("master.__main__._opencode_version", lambda _: (1, 18, 16))

    assert main(["--config", str(config), "doctor"]) == 1
    assert "base checkout is detached; configure base_branch" in capsys.readouterr().out


def test_cli_doctor_accepts_configured_branch_from_detached_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test"], check=True)
    (tmp_path / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "initial"], check=True)
    branch = subprocess.run(
        ["git", "-C", str(tmp_path), "symbolic-ref", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "--detach", "-q"], check=True)
    config = config_file(tmp_path)
    with config.open("a", encoding="utf-8") as stream:
        stream.write(f'base_branch = "{branch}"\n')
    monkeypatch.setattr("master.__main__._opencode_version", lambda _: (1, 18, 16))
    monkeypatch.setattr("master.__main__._opencode_capability_errors", lambda *_: [])

    assert main(["--config", str(config), "doctor"]) == 0


def test_stream_and_split_layout_render_inputs() -> None:
    output = io.StringIO()
    renderer = StreamRenderer(output)
    notice = Notification("alpha", "finished", category=NotificationCategory.DECISION)
    pending = Notification("alpha", "choose a target", NotificationLevel.INPUT, True)

    renderer.render([notice])
    layout = SplitLayout.render([notice], [pending])

    assert output.getvalue() == "finished\n"
    assert "[info]" not in output.getvalue()
    assert "PENDING INPUTS" in layout
    assert "choose a target" in layout


def test_voice_timestamp_prefix() -> None:
    assert TIMESTAMP_PREFIX.sub("", "[00:01:02.000 --> 00:01:03.000] hello") == "hello"


def test_voice_capture_default_silence_timeout() -> None:
    assert VoiceCapture(("fake-whisper",)).silence_seconds == 3.0


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "[00:01:02.000 --> 00:01:03.000] [BLANK_AUDIO]",
        "(silence)",
        "(humming)",
        "[buzzing and breathing]",
        "(birds chirping)\r        (keyboard clicking)",
        "(bell chimes)",
        "[MUSIC PLAYING] (dramatic music)",
        "[Start speaking]",
        "(speaking in a foreign language)",
        "(speaking Spanish)",
        "mouse clicking",
        "crowd cheering",
        "baby crying",
        "umm... uh",
        "你好，这是一个测试",
        "Привет, это тест",
        "...",
        "\x1b[2K[noise]",
    ],
)
def test_voice_discards_empty_or_noisy_transcripts(raw: str) -> None:
    assert normalize_transcript(raw) is None


def test_voice_normalizes_spoken_transcript() -> None:
    raw = "[00:01:02.000 --> 00:01:03.000]  fix the TUI  "

    assert normalize_transcript(raw) == "fix the TUI"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("(background noise) fix the TUI", "fix the TUI"),
        ("(mouse clicking) fix the TUI", "fix the TUI"),
        ("[crowd cheering] fix the TUI", "fix the TUI"),
        ("(baby crying) fix the TUI", "fix the TUI"),
        ("[music] please add a status line", "please add a status line"),
        ("[Start speaking] Clear the Master's Stream", "Clear the Master's Stream"),
        ("Please support José's project", "Please support José's project"),
        ("mouse", "mouse"),
        ("support (mouse) input", "support (mouse) input"),
    ],
)
def test_voice_keeps_actionable_speech_around_noise(raw: str, expected: str) -> None:
    assert normalize_transcript(raw) == expected


@pytest.mark.asyncio
async def test_voice_capture_never_yields_noise_to_input_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeStdout:
        def __init__(self) -> None:
            self.lines = iter(
                [
                    b"(humming)\n",
                    b"[buzzing and breathing]\n",
                    "Привет, это тест\n".encode(),
                    b"(background noise) fix the TUI\n",
                    b"",
                ]
            )

        async def read(self, _: int = -1) -> bytes:
            return next(self.lines)

    class FakeProcess:
        stdout = FakeStdout()
        returncode = 0

        async def wait(self) -> int:
            return 0

    async def fake_subprocess(*_: object, **__: object) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)

    captured = [line async for line in VoiceCapture(("fake-whisper",)).lines()]

    assert captured == ["fix the TUI"]


def test_voice_merges_rolling_and_overlapping_transcripts() -> None:
    text = merge_transcript("change the master stream", "the master stream log format")
    text = merge_transcript(text, "log format to use colors")

    assert text == "change the master stream log format to use colors"


def test_voice_deduplicates_repeated_rolling_transcripts() -> None:
    assert merge_transcript("change the log format", "Change the log format.") == (
        "change the log format"
    )
    assert merge_transcript("change the log format", "the log format") == ("change the log format")


@pytest.mark.asyncio
async def test_voice_capture_emits_one_command_after_silence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = asyncio.Event()

    class FakeStdout:
        def __init__(self) -> None:
            self.lines = iter(
                [
                    b"change the master stream\n",
                    b"the master stream log format\n",
                    b"[background noise]\n",
                ]
            )

        async def read(self, _: int = -1) -> bytes:
            try:
                return next(self.lines)
            except StopIteration:
                await blocked.wait()
                return b""

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None

        async def wait(self) -> int:
            return 0

    async def fake_subprocess(*_: object, **__: object) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)
    capture = VoiceCapture(("fake-whisper",), silence_seconds=0.01)
    stream = capture.lines()

    command = await anext(stream)
    await stream.aclose()

    assert command == "change the master stream log format"


@pytest.mark.asyncio
async def test_voice_capture_waits_for_silence_after_carriage_return_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = asyncio.Event()

    class FakeStdout:
        def __init__(self) -> None:
            self.updates = iter(
                [
                    b"\rsimplify the master stream",
                    b"\rsimplify the master stream timestamps omit seconds",
                    b"\rsimplify the master stream timestamps omit seconds hide labels",
                ]
            )

        async def read(self, _: int = -1) -> bytes:
            try:
                update = next(self.updates)
            except StopIteration:
                await blocked.wait()
                return b""
            await asyncio.sleep(0.006)
            return update

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None

        async def wait(self) -> int:
            return 0

    async def fake_subprocess(*_: object, **__: object) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)
    capture = VoiceCapture(("fake-whisper",), silence_seconds=0.01)
    stream = capture.lines()

    command = await anext(stream)
    await stream.aclose()

    assert command == "simplify the master stream timestamps omit seconds hide labels"


@pytest.mark.asyncio
async def test_voice_capture_times_out_an_unterminated_first_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = asyncio.Event()

    class FakeStdout:
        sent = False

        async def read(self, _: int = -1) -> bytes:
            if not self.sent:
                self.sent = True
                return b"short voice request"
            await blocked.wait()
            return b""

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None

        async def wait(self) -> int:
            return 0

    async def fake_subprocess(*_: object, **__: object) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)
    capture = VoiceCapture(("fake-whisper",), silence_seconds=0.01)
    stream = capture.lines()

    command = await anext(stream)
    await stream.aclose()

    assert command == "short voice request"


@pytest.mark.asyncio
@pytest.mark.parametrize("end_phrase", ["that's it", "send it", "send it to me"])
async def test_voice_capture_flushes_on_end_phrase(
    monkeypatch: pytest.MonkeyPatch, end_phrase: str
) -> None:
    class FakeStdout:
        def __init__(self) -> None:
            self.lines = iter(
                [b"change the timestamps\n", f"remove seconds, {end_phrase}\n".encode(), b""]
            )

        async def read(self, _: int = -1) -> bytes:
            return next(self.lines)

    class FakeProcess:
        stdout = FakeStdout()
        returncode = 0

        async def wait(self) -> int:
            return 0

    async def fake_subprocess(*_: object, **__: object) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)

    captured = [line async for line in VoiceCapture(("fake-whisper",)).lines()]

    assert captured == ["change the timestamps remove seconds"]
