from __future__ import annotations

import asyncio
import io
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from master.__main__ import main
from master.config import MasterConfig
from master.core.loop import MasterApplication, enqueue_input
from master.core.models import Notification, NotificationLevel, RuntimeState
from master.core.state import StateStore
from master.tracking.backlog import BacklogStore
from master.tracking.tasks import FeedbackStatus, Task, TaskState
from master.ui.layout import SplitLayout
from master.ui.stream import StreamRenderer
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


@pytest.mark.asyncio
async def test_application_queues_user_task_without_agent(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)

    await app.handle_input("implement audit logging")

    tasks = BacklogStore(config.data_dir / "backlogs").for_project("project-0").load()
    assert len(tasks) == 1
    assert tasks[0].title == "implement audit logging"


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
    app.state.active_tasks["project-0"] = task.id
    app.state.waiting_tasks["project-0"] = task.id
    await app.notifications.publish(
        Notification("project-0", "Which database?", NotificationLevel.INPUT, True)
    )
    manager = app.managers.get("project-0")
    manager.resume_waiting = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("project-0 use SQLite")

    manager.resume_waiting.assert_awaited_once()
    assert manager.resume_waiting.await_args.args[0] == "project-0 use SQLite"
    assert app.notifications.pending == ()


@pytest.mark.asyncio
async def test_failed_waiting_answer_keeps_pending_question(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Choose storage")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    app.state.active_tasks["project-0"] = task.id
    app.state.waiting_tasks["project-0"] = task.id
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
async def test_waiting_answer_resolves_project_prompt_not_newer_master_prompt(
    tmp_path: Path,
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    backlog = app.backlogs.for_project("project-0")
    task = Task.create("Choose storage")
    backlog.add(task)
    backlog.transition(task.id, TaskState.STARTED)
    app.state.active_tasks["project-0"] = task.id
    app.state.waiting_tasks["project-0"] = task.id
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
    app.state.active_tasks["project-0"] = waiting.id
    app.state.waiting_tasks["project-0"] = waiting.id
    manager = app.managers.get("project-0")
    manager.resume_waiting = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("project-0 implement audit logging")

    manager.resume_waiting.assert_not_awaited()
    assert [task.state for task in backlog.load()] == [TaskState.STARTED, TaskState.QUEUED]


def test_waiting_task_is_not_scheduled_for_restart_recovery(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    state = RuntimeState(
        active_tasks={"project-0": "task-1"},
        waiting_tasks={"project-0": "task-1"},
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

    assert app.state.active_tasks == {"project-0": task.id}
    assert app._recover_tasks == {task.id}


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
async def test_new_user_task_preempts_current_execution(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    started = asyncio.Event()

    async def running() -> None:
        started.set()
        await asyncio.Event().wait()

    execution = asyncio.create_task(running())
    app._execution_tasks["project-0"] = execution
    await started.wait()

    await app.handle_input("implement audit logging")

    assert execution.cancelled()
    assert app.backlogs.for_project("project-0").load()[0].title == "implement audit logging"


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
        "manager acknowledged feedback" in item.message
        for item in app.notifications.history
    )


@pytest.mark.asyncio
async def test_clear_tasks_cancels_work_and_empties_all_manager_queues(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)
    for project in ("project-0", "project-1"):
        app.backlogs.for_project(project).add(Task.create(f"Task for {project}"))
        app.state.active_tasks[project] = "stale-task"
    app._preempt_project = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("/clear-tasks")

    assert all(
        not app.backlogs.for_project(project).load()
        for project in ("project-0", "project-1")
    )
    assert app.state.active_tasks == {}
    assert app.state.waiting_tasks == {}
    assert app._preempt_project.await_count == 2
    assert app.notifications.history[-1].message == "cleared 2 tasks from manager queues"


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


def test_manager_queue_snapshot_shows_all_managers_and_tasks(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, projects=2))
    app = MasterApplication(config)
    task = Task.create("Build transparent task queue")
    app.backlogs.for_project("project-0").add(task)

    queues = app.manager_queue_snapshot()

    assert [queue.project for queue in queues] == ["project-0", "project-1"]
    assert queues[0].tasks[0].title == task.title
    assert queues[1].tasks == ()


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

    assert "[alpha] finished" in output.getvalue()
    assert "[info]" not in output.getvalue()
    assert "PENDING INPUTS" in layout
    assert "choose a target" in layout


def test_voice_timestamp_prefix() -> None:
    assert TIMESTAMP_PREFIX.sub("", "[00:01:02.000 --> 00:01:03.000] hello") == "hello"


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
    assert merge_transcript("change the log format", "the log format") == (
        "change the log format"
    )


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
async def test_voice_capture_flushes_on_thats_it(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeStdout:
        def __init__(self) -> None:
            self.lines = iter([b"change the timestamps\n", b"remove seconds, that's it\n", b""])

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
