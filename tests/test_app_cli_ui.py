from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from master.__main__ import main
from master.config import MasterConfig
from master.core.loop import MasterApplication, enqueue_input
from master.core.models import (
    InputSource,
    Notification,
    NotificationLevel,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
    VoiceDraftStatus,
)
from master.core.state import StateStore
from master.harness.manager import ScheduleAction, ScheduleDecision
from master.harness.router import MasterDecision, MasterIntent, MasterRoute, RoutingError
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


@pytest.mark.asyncio
async def test_application_queues_user_task_without_agent(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)

    await app.handle_input("implement audit logging")

    tasks = BacklogStore(config.data_dir / "backlogs").for_project("project-0").load()
    assert len(tasks) == 1
    assert tasks[0].title == "implement audit logging"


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
        return_value=MasterDecision(
            (MasterRoute(MasterIntent.STATUS, response="No tasks are active."),),
            confidence=0.9,
        )
    )

    await app.handle_input("what is currently running?")

    assert app.notifications.history[-1].message == "No tasks are active."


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
async def test_low_confidence_typed_prompt_is_replaced_without_stream_spam(
    tmp_path: Path,
) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=RoutingError("routing confidence too low", confidence=0.3)
    )

    await app.handle_input("first incomplete request")
    await app.handle_input("second incomplete request")

    assert len(app.notifications.pending) == 1
    assert len(app.notifications.history) == 1
    assert "0.3" not in app.notifications.history[0].message
    assert app.state.pending_route is not None
    assert app.state.pending_route.request == "second incomplete request"


@pytest.mark.asyncio
async def test_ambiguous_voice_replaces_one_prompt_without_numeric_noise(
    tmp_path: Path,
) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=RoutingError("routing confidence too low", confidence=0.49)
    )

    await app.handle_input("maybe change that", source=InputSource.VOICE)
    await app.handle_input("change the other thing", source=InputSource.VOICE)

    assert len(app.notifications.pending) == 1
    assert len(app.notifications.history) == 1
    assert "0.49" not in app.notifications.history[0].message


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
        return_value=MasterDecision(
            (MasterRoute(MasterIntent.FEEDBACK, "project-0", task_id=task.id),),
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
        if item.message == f"manager accepted feedback for {task.id}"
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
async def test_application_records_meta_feedback(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)

    await app.handle_input("the system sends too many notifications")

    assert "too many notifications" in app.meta_learning.prompt()


@pytest.mark.asyncio
async def test_application_requests_project_for_ambiguous_input(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)

    await app.handle_input("looks fine")

    assert app.notifications.pending[0].needs_input


@pytest.mark.asyncio
async def test_application_persists_ambiguous_and_pending_input(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)

    await app.handle_input("looks fine")
    restored = MasterApplication(config)

    assert restored.state.ambiguous_inputs == ["looks fine"]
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
    await app.notifications.publish(
        Notification("project-0", "Which database?", NotificationLevel.INPUT, True)
    )
    manager = app.managers.get("project-0")
    manager.resume_waiting = AsyncMock()  # type: ignore[method-assign]
    manager.schedule = AsyncMock(  # type: ignore[method-assign]
        return_value=ScheduleDecision(ScheduleAction.QUEUE)
    )

    await app.handle_input("project-0 use SQLite")

    manager.resume_waiting.assert_awaited_once()
    assert manager.resume_waiting.await_args.args[0] == "project-0 use SQLite"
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
            (MasterRoute(MasterIntent.ANSWER, "project-0", task_id=task.id),),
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
    pending = Notification("project-0", "Which database?", NotificationLevel.INPUT, True)
    await app.notifications.publish(pending)
    manager = app.managers.get("project-0")
    manager.resume_waiting = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("manager unavailable")
    )

    with pytest.raises(RuntimeError, match="manager unavailable"):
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
            (MasterRoute(MasterIntent.FEEDBACK, "project-0", task_id=waiting.id),),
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
    project_pending = Notification("project-0", "Which database?", NotificationLevel.INPUT, True)
    master_pending = Notification("master", "Restart now?", NotificationLevel.INPUT, True)
    await app.notifications.publish(project_pending)
    await app.notifications.publish(master_pending)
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
async def test_feedback_attaches_to_inferred_task_and_reaches_manager(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Improve the task queue panel")
    backlog.add(task)
    manager = app.managers.get("project-0")
    manager.forward = AsyncMock(  # type: ignore[method-assign]
        return_value={"target_task_id": task.id, "notification": "feedback applied"}
    )

    await app.handle_input("instead show worker status inline")

    feedback = backlog.get(task.id).feedback
    assert len(feedback) == 1
    assert feedback[0].text == "instead show worker status inline"
    assert feedback[0].status is FeedbackStatus.MANAGER
    assert any(
        "manager acknowledged feedback" in item.message for item in app.notifications.history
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
async def test_clear_stream_preserves_conversation_and_pending_input(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    pending = Notification("master", "Which project?", needs_input=True)
    await app.notifications.publish(Notification("master", "Previous response"))
    await app.notifications.publish(pending)
    conversation = object()
    app.master_router.handle = conversation  # type: ignore[assignment]
    app.master_router.route = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("/clear-stream")

    assert app.notifications.history == ()
    assert app.notifications.pending == (pending,)
    assert app.master_router.handle is conversation
    app.master_router.route.assert_not_awaited()


@pytest.mark.asyncio
async def test_clear_resets_master_dream_and_reports_outcome(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.clear = AsyncMock()  # type: ignore[method-assign]
    app.master_router.route = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("/clear")

    app.master_router.clear.assert_awaited_once_with()
    app.master_router.route.assert_not_awaited()
    assert app.notifications.history[-1].message == "master dream cleared"


@pytest.mark.asyncio
async def test_voice_clear_invokes_clear_without_routing(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.clear = AsyncMock()  # type: ignore[method-assign]
    app.master_router.route = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("/clear", source=InputSource.VOICE)

    app.master_router.clear.assert_awaited_once_with()
    app.master_router.route.assert_not_awaited()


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
async def test_ambiguous_feedback_is_attached_after_task_selection(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    queue_task = Task.create("Improve the task queue panel")
    voice_task = Task.create("Tune voice filtering")
    backlog.add(queue_task)
    backlog.add(voice_task)
    manager = app.managers.get("project-0")
    manager.forward = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            {"needs_input": True, "notification": "Which task?"},
            {"target_task_id": queue_task.id, "notification": "feedback applied"},
        ]
    )

    await app.handle_input("instead make it more compact")
    await app.handle_input("the task queue panel")

    assert backlog.get(queue_task.id).feedback[0].text == "instead make it more compact"
    assert backlog.get(voice_task.id).feedback == ()


@pytest.mark.asyncio
async def test_ambiguous_feedback_context_survives_restart(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    queue_task = Task.create("Improve the task queue panel")
    voice_task = Task.create("Tune voice filtering")
    backlog.add(queue_task)
    backlog.add(voice_task)
    app.managers.get("project-0").forward = AsyncMock(  # type: ignore[method-assign]
        return_value={"needs_input": True, "notification": "Which task?"}
    )

    await app.handle_input("instead make it more compact")

    restored = MasterApplication(config)
    restored.managers.get("project-0").forward = AsyncMock(  # type: ignore[method-assign]
        return_value={"target_task_id": queue_task.id, "notification": "feedback applied"}
    )
    await restored.handle_input("the task queue panel")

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
async def test_inbox_records_input_before_deleting_file(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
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
async def test_replayed_inbox_task_is_idempotent(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)

    await app.handle_input("implement inbox durability", "message-1")
    await app.handle_input("implement inbox durability", "message-1")

    tasks = app.backlogs.for_project("project-0").load()
    assert len(tasks) == 1
    assert tasks[0].id == "inbox-message-1"


def test_enqueue_input_is_atomic_json(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))

    destination = enqueue_input(config, "hello")

    assert destination.suffix == ".json"
    assert '"hello"' in destination.read_text(encoding="utf-8")
    assert not list(destination.parent.glob("*.tmp"))


def test_cli_doctor_and_backlog(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = config_file(tmp_path)

    assert main(["--config", str(config), "doctor"]) == 0
    assert main(["--config", str(config), "backlog", "add", "project-0", "Manual task"]) == 0
    task_id = capsys.readouterr().out.strip().splitlines()[-1]
    assert main(["--config", str(config), "backlog", "list", "project-0"]) == 0
    assert task_id in capsys.readouterr().out


def test_stream_and_split_layout_render_inputs() -> None:
    output = io.StringIO()
    renderer = StreamRenderer(output)
    notice = Notification("alpha", "finished")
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
        ("[music] please add a status line", "please add a status line"),
        ("[Start speaking] Clear the Master's Stream", "Clear the Master's Stream"),
        ("Please support José's project", "Please support José's project"),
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
