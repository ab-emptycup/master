from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import RichLog, Static

from master.core.models import Notification, NotificationLevel, VoiceDraft, VoiceDraftStatus
from master.core.queue import NotificationBus
from master.ui.tui import (
    TASK_STATUS_PRESENTATIONS,
    AdaptiveComposer,
    ManagerQueueView,
    MasterTUI,
    TaskQueueLog,
    TaskQueueView,
    WorkerQueueView,
    safe_display_text,
    task_status_presentation,
)


def test_safe_display_text_removes_terminal_control_sequences() -> None:
    corrupted = "\x1b[2K \x1b[31m[BLANK_AUDIO]\x1b[0m\r Add an option"

    assert safe_display_text(corrupted, single_line=True) == "[BLANK_AUDIO] Add an option"


def test_safe_display_text_removes_terminal_hyperlinks() -> None:
    linked = "\x1b]8;;https://example.test\x07visible\x1b]8;;\x07"

    assert safe_display_text(linked) == "visible"


@pytest.mark.parametrize(
    ("state", "activity", "label", "style"),
    [
        ("working", "", "working", "bold #88c0d0"),
        ("started", "waiting", "working", "bold #88c0d0"),
        ("done", "", "done", "bold #a3be8c"),
        ("completed", "", "done", "bold #a3be8c"),
        ("failed", "", "failed", "bold #bf616a"),
        ("planning", "", "planning", "bold #d08770"),
        ("queued", "planning", "planning", "bold #d08770"),
        ("queued", "", "queued", "bold #ebcb8b"),
    ],
)
def test_task_status_presentation_normalizes_labels_and_colors(
    state: str, activity: str, label: str, style: str
) -> None:
    assert task_status_presentation(state, activity) == (label, style)


def queue(project: str, *states: str) -> ManagerQueueView:
    return ManagerQueueView(
        project,
        "idle",
        tuple(
            TaskQueueView(f"{project}-{index}", f"{project} task {index}", state, state)
            for index, state in enumerate(states)
        ),
    )


def test_prioritized_manager_queues_limits_one_manager_to_twenty_tasks() -> None:
    managers = (queue("alpha", *("queued" for _ in range(25))),)

    limited = MasterTUI.prioritized_manager_queues(managers)

    assert len(limited[0].tasks) == 20
    assert [task.id for task in limited[0].tasks] == [f"alpha-{index}" for index in range(20)]


def test_prioritized_manager_queues_evenly_allocates_multiple_managers() -> None:
    managers = (
        queue("alpha", *("queued" for _ in range(20))),
        queue("beta", *("queued" for _ in range(20))),
        queue("gamma", *("queued" for _ in range(20))),
    )

    limited = MasterTUI.prioritized_manager_queues(managers)

    assert [manager.project for manager in limited] == ["alpha", "beta", "gamma"]
    assert [len(manager.tasks) for manager in limited] == [7, 7, 6]


def test_prioritized_manager_queues_redistributes_unused_capacity() -> None:
    managers = (
        queue("alpha", "queued"),
        queue("beta", *("queued" for _ in range(20))),
        queue("gamma", *("queued" for _ in range(20))),
    )

    limited = MasterTUI.prioritized_manager_queues(managers)

    assert [len(manager.tasks) for manager in limited] == [1, 10, 9]


def test_prioritized_manager_queues_prefers_active_tasks_when_truncated() -> None:
    managers = (queue("alpha", *("done" for _ in range(20)), "queued", "started"),)

    limited = MasterTUI.prioritized_manager_queues(managers)

    assert [task.state for task in limited[0].tasks[:2]] == ["started", "queued"]
    assert len(limited[0].tasks) == 20


def test_prioritized_manager_queues_prefers_started_tasks_over_queued() -> None:
    managers = (queue("alpha", *("queued" for _ in range(20)), "started"),)

    limited = MasterTUI.prioritized_manager_queues(managers)

    assert limited[0].tasks[0].state == "started"
    assert len(limited[0].tasks) == 20


def test_prioritized_manager_queues_keeps_all_tasks_below_capacity() -> None:
    managers = (queue("alpha", "queued", "done"), queue("beta", "started", "done"))

    limited = MasterTUI.prioritized_manager_queues(managers)

    assert [[task.id for task in manager.tasks] for manager in limited] == [
        ["alpha-0", "alpha-1"],
        ["beta-0", "beta-1"],
    ]


def test_prioritized_manager_queues_never_exceeds_twenty_tasks() -> None:
    managers = tuple(
        queue(f"project-{index}", *("queued" for _ in range(20))) for index in range(7)
    )

    limited = MasterTUI.prioritized_manager_queues(managers)

    assert sum(len(manager.tasks) for manager in limited) == 20


def test_prioritized_manager_queues_tracks_tasks_hidden_by_overflow() -> None:
    managers = tuple(queue(f"project-{index}", "queued") for index in range(21))

    limited = MasterTUI.prioritized_manager_queues(managers)

    assert sum(len(manager.tasks) for manager in limited) == 20
    assert [manager.hidden_task_count for manager in limited] == [0] * 20 + [1]


@pytest.mark.parametrize(
    ("level", "style"),
    [
        (NotificationLevel.INFO, "#7b8794"),
        (NotificationLevel.ACTIVE, "bold #88c0d0"),
        (NotificationLevel.PENDING, "bold #ebcb8b"),
        (NotificationLevel.SUCCESS, "bold #a3be8c"),
        (NotificationLevel.DECISION, "#a3be8c"),
        (NotificationLevel.WARNING, "bold #d08770"),
        (NotificationLevel.INPUT, "bold #ebcb8b"),
        (NotificationLevel.ERROR, "bold #bf616a"),
    ],
)
def test_format_notification_shows_only_colored_message(
    level: NotificationLevel, style: str
) -> None:
    notification = Notification(
        "master",
        "Rendered message",
        level,
        level is NotificationLevel.INPUT,
        created_at="2026-08-13T12:34:56+00:00",
    )

    rendered = MasterTUI.format_notification(notification)

    assert rendered.plain == notification.message
    assert rendered.spans[-1].start == 0
    assert str(rendered.spans[-1].style) == style


@pytest.mark.asyncio
async def test_tui_submits_interrupts_and_toggles_voice_with_vv(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    submitted: list[str] = []
    voice = {"enabled": False}

    async def submit(text: str) -> None:
        submitted.append(text)

    async def toggle(enabled: bool) -> None:
        voice["enabled"] = enabled

    tui = MasterTUI(
        notifications,
        submit,
        toggle,
        lambda: voice["enabled"],
        lambda: None,
    )

    async with tui.run_test(size=(120, 40)) as pilot:
        assert tui.query_one("#pending", Static).display is False
        assert not any(
            "ORCHESTRATOR CONSOLE" in widget.render().plain
            for widget in tui.query("#titlebar")
        )
        task_input = tui.query_one("#task-input", AdaptiveComposer)
        task_input.load_text("interrupt the current task")
        await pilot.press("enter")
        await pilot.pause()

        assert submitted == ["interrupt the current task"]

        task_input.load_text("vv")
        await pilot.pause()

        assert voice["enabled"] is True
        assert task_input.text == ""


@pytest.mark.asyncio
async def test_stream_selection_attaches_and_removes_reply_reference(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    await notifications.publish(
        Notification("alpha", "First", id="first", task_id="task-1", category="decision")
    )
    await notifications.publish(
        Notification(
            "beta",
            "Second",
            id="second",
            worker_id="worker-2",
            data={"author": "Ada"},
            category="decision",
        )
    )
    submitted: list[tuple[str, object]] = []

    async def ignore(_: bool) -> None:
        pass

    async def submit_reference(text: str, reference: object) -> bool:
        submitted.append((text, reference))
        return True

    tui = MasterTUI(
        notifications,
        lambda _: None,
        ignore,
        lambda: False,
        lambda: None,
        submit_referenced_input=submit_reference,  # type: ignore[arg-type]
    )
    async with tui.run_test(size=(100, 30)) as pilot:
        composer = tui.query_one("#task-input", AdaptiveComposer)
        await pilot.press("up", "up", "up", "down")
        assert tui._selected_stream_id == "second"
        assert tui.query_one("#stream", RichLog).lines[-1].text.startswith("▶ Second")

        await pilot.press("right")
        reference_text = tui.query_one("#reply-reference-text", Static)
        assert "Replying to Ada: Second" in str(reference_text.render())

        composer.load_text("Please revise it")
        await pilot.press("enter")
        assert submitted[0][0] == "Please revise it"
        assert submitted[0][1].project == "beta"
        assert tui.query_one("#reply-reference").display is False


@pytest.mark.asyncio
async def test_stream_history_refresh_preserves_existing_selection(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    await notifications.publish(Notification("master", "Selected", id="selected"))

    async def ignore(_: object) -> None:
        pass

    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None)
    async with tui.run_test(size=(100, 30)) as pilot:
        await pilot.press("up")
        notifications.set_hidden_before("2000-01-01T00:00:00+00:00")
        tui._sync_stream_history()

        assert tui._selected_stream_id == "selected"
        assert tui.query_one("#stream", RichLog).lines[0].text.startswith("▶ Selected")

        await pilot.press("right")
        assert tui.query_one("#reply-reference").display is True
        await pilot.click("#remove-reference")
        assert tui.query_one("#reply-reference").display is False


@pytest.mark.asyncio
async def test_stream_reference_keeps_composer_editing_and_survives_failed_submit(
    tmp_path: Path,
) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    await notifications.publish(
        Notification("alpha", "Reference", id="reference", category="decision")
    )

    async def ignore(_: bool) -> None:
        pass

    async def fail(_: str, __: object) -> bool:
        return False

    tui = MasterTUI(
        notifications,
        lambda _: None,
        ignore,
        lambda: False,
        lambda: None,
        submit_referenced_input=fail,  # type: ignore[arg-type]
    )
    async with tui.run_test(size=(100, 30)) as pilot:
        composer = tui.query_one("#task-input", AdaptiveComposer)
        composer.load_text("edit")
        composer.cursor_location = (0, 0)
        await pilot.press("right")
        assert composer.cursor_location == (0, 1)
        composer.clear()
        await pilot.press("up", "right")
        composer.load_text("Reply")
        await pilot.press("enter")
        assert composer.text == "Reply"
        assert tui.query_one("#reply-reference").display is True


@pytest.mark.asyncio
async def test_stream_reference_is_consumed_by_voice_submission(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    await notifications.publish(
        Notification("alpha", "Voice target", id="voice-target", category="decision")
    )
    draft = {"value": VoiceDraft("Voice reply", VoiceDraftStatus.PAUSED)}
    submitted: list[tuple[str, object]] = []

    async def ignore(_: object) -> None:
        pass

    async def submit_voice(text: str, reference: object) -> None:
        submitted.append((text, reference))
        draft["value"] = None

    tui = MasterTUI(
        notifications,
        ignore,
        ignore,
        lambda: True,
        lambda: None,
        voice_draft=lambda: draft["value"],
        submit_voice_draft=submit_voice,  # type: ignore[arg-type]
    )
    async with tui.run_test(size=(100, 30)) as pilot:
        await pilot.press("up", "right", "enter")
        assert submitted[0][0] == "Voice reply"
        assert submitted[0][1].notification_id == "voice-target"
        assert tui.query_one("#reply-reference").display is False


@pytest.mark.asyncio
async def test_adaptive_composer_wraps_grows_and_caps_at_ten_rows(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None)
    async with tui.run_test(size=(80, 24)) as pilot:
        composer = tui.query_one("#task-input", AdaptiveComposer)
        assert composer.soft_wrap
        assert composer.content_region.height == 1

        composer.load_text("one\ntwo\nthree")
        await pilot.pause()
        assert composer.content_region.height == 3

        composer.load_text("x" * 200)
        await pilot.pause()
        assert composer.virtual_size.height > 1
        assert composer.region.height > 2

        composer.load_text("\n".join(str(index) for index in range(20)))
        await pilot.pause()
        assert composer.region.height == 10
        assert composer.show_vertical_scrollbar


@pytest.mark.asyncio
async def test_adaptive_composer_shift_enter_replaces_selection_and_enter_submits_multiline(
    tmp_path: Path,
) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    submitted: list[str] = []

    async def submit(text: str) -> None:
        submitted.append(text)

    async def ignore(_: bool) -> None:
        pass

    tui = MasterTUI(notifications, submit, ignore, lambda: False, lambda: None)
    async with tui.run_test(size=(80, 24)) as pilot:
        composer = tui.query_one("#task-input", AdaptiveComposer)
        composer.load_text(" abc ")
        composer.selection = ((0, 2), (0, 3))
        await pilot.press("shift+enter")
        assert composer.text == " a\nc "

        await pilot.press("enter")
        await pilot.pause()

        assert submitted == ["a\nc"]
        assert composer.text == ""
        assert composer.content_region.height == 1


@pytest.mark.asyncio
async def test_tui_edits_submits_and_cancels_voice_draft(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    draft: dict[str, VoiceDraft | None] = {
        "value": VoiceDraft("change responses to yellow", VoiceDraftStatus.PAUSED)
    }
    submitted: list[str] = []
    cancelled: list[bool] = []

    async def ignore_input(_: str) -> None:
        pass

    async def ignore_voice(_: bool) -> None:
        pass

    def update(text: str) -> None:
        assert draft["value"] is not None
        draft["value"].text = text

    async def submit(text: str) -> None:
        submitted.append(text)
        draft["value"] = None

    async def cancel() -> None:
        cancelled.append(True)
        draft["value"] = None

    tui = MasterTUI(
        notifications,
        ignore_input,
        ignore_voice,
        lambda: True,
        lambda: None,
        voice_draft=lambda: draft["value"],
        update_voice_draft=update,
        submit_voice_draft=submit,
        cancel_voice_draft=cancel,
    )

    async with tui.run_test(size=(120, 40)) as pilot:
        task_input = tui.query_one("#task-input", AdaptiveComposer)
        assert task_input.text == "change responses to yellow"
        task_input.load_text("change responses to yellow ")
        await pilot.pause(0.6)
        assert draft["value"] is not None
        assert draft["value"].text.endswith(" ")
        assert task_input.text.endswith(" ")
        task_input.load_text("change responses\nto bright yellow")
        await pilot.press("enter")
        await pilot.pause()
        assert submitted == ["change responses\nto bright yellow"]

        draft["value"] = VoiceDraft("discard this", VoiceDraftStatus.LISTENING)
        tui._sync_status()
        await pilot.press("escape")
        await pilot.pause()
        assert cancelled == [True]
        assert task_input.text == ""
        assert task_input.content_region.height == 1


@pytest.mark.asyncio
async def test_tui_preserves_command_c_copy_for_selected_input(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    submitted: list[str] = []

    async def submit(text: str) -> None:
        submitted.append(text)

    async def ignore_voice(_: bool) -> None:
        pass

    tui = MasterTUI(notifications, submit, ignore_voice, lambda: False, lambda: None)

    async with tui.run_test(size=(100, 30)) as pilot:
        task_input = tui.query_one("#task-input", AdaptiveComposer)
        task_input.load_text("copy me")
        task_input.action_select_all()
        await pilot.press("super+c")
        await pilot.pause()

        assert tui.clipboard == "copy me"
        assert submitted == []


@pytest.mark.asyncio
async def test_tui_only_shows_pending_panel_for_questions(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore_input(_: str) -> None:
        pass

    async def ignore_voice(_: bool) -> None:
        pass

    tui = MasterTUI(notifications, ignore_input, ignore_voice, lambda: False, lambda: None)

    async with tui.run_test(size=(100, 30)) as pilot:
        pending = tui.query_one("#pending", Static)
        assert pending.display is False

        await notifications.publish(
            Notification("master", "Which task?", NotificationLevel.INPUT, True)
        )
        await pilot.pause()

        assert pending.display is True
        assert "Which task?" in str(pending.render())


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [(120, 40), (80, 24)])
async def test_tui_panes_and_prompt_fit_terminal(tmp_path: Path, size: tuple[int, int]) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    queues = (
        ManagerQueueView(
            "master",
            "workers",
            (TaskQueueView("task-1", "Improve the TUI borders", "started", "workers 1/1"),),
        ),
    )
    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None, lambda: queues)

    async with tui.run_test(size=size):
        headings = [heading.render().plain for heading in tui.query(".section-heading")]
        stream = tui.query_one("#stream-pane").region
        queue = tui.query_one("#queue-pane").region
        prompt = tui.query_one("#task-input").region
        footer = tui.query_one("Footer").region

        assert headings == ["STREAM", "QUEUE"]
        assert not tui.query("#session-tail")
        assert not any(
            "ORCHESTRATOR CONSOLE" in widget.render().plain
            for widget in tui.query("#titlebar")
        )
        assert stream.y == queue.y
        assert stream.bottom == queue.bottom
        assert stream.right == queue.x
        assert prompt.x > stream.x
        assert prompt.right < stream.right
        assert prompt.bottom < stream.bottom
        assert footer.y == stream.bottom
        assert footer.bottom == size[1]


@pytest.mark.asyncio
async def test_tui_excludes_acknowledged_and_forwarded_feedback_from_task_queue(
    tmp_path: Path,
) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    queues = (
        ManagerQueueView(
            "master",
            "workers",
            (
                TaskQueueView(
                    "task-1",
                    "Improve the task queue",
                    "started",
                    "manager working",
                    (
                        ("received", "Keep this visible"),
                        ("manager", "Hide this acknowledgement"),
                        ("worker", "Hide this worker message"),
                    ),
                ),
            ),
        ),
    )
    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None, lambda: queues)

    async with tui.run_test(size=(100, 30)):
        rendered = "\n".join(line.text for line in tui.query_one("#task-queues", RichLog).lines)

        assert "Improve the task queue  working  manager working" in rendered
        assert "Keep this visible" in rendered
        assert "feedback received" in rendered
        assert "Hide this acknowledgement" not in rendered
        assert "manager acknowledged" not in rendered
        assert "Hide this worker message" not in rendered
        assert "sent to worker" not in rendered


@pytest.mark.asyncio
async def test_tui_renders_explicit_canonical_status_for_each_task_state(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    queues = (
        ManagerQueueView(
            "alpha",
            "idle",
            (
                TaskQueueView("working", "Working task", "started", "workers 1/1"),
                TaskQueueView("planning", "Planning task", "queued", "planning"),
                TaskQueueView("queued", "Queued task", "queued", "queued"),
            ),
        ),
        ManagerQueueView(
            "beta",
            "idle",
            (
                TaskQueueView("done", "Done task", "completed", "completed"),
                TaskQueueView("failed", "Failed task", "failed", "failed"),
            ),
        ),
    )
    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None, lambda: queues)

    async with tui.run_test(size=(100, 30)):
        rendered = "\n".join(line.text for line in tui.query_one("#task-queues", RichLog).lines)

        assert "Working task  working  workers 1/1" in rendered
        assert "Planning task  planning" in rendered
        assert "planning  planning" not in rendered
        assert "Queued task  queued" in rendered
        assert "queued  queued" not in rendered
        assert "Done task  done" in rendered
        assert "done  completed" not in rendered
        assert "Failed task  failed" in rendered
        assert "failed  failed" not in rendered


@pytest.mark.asyncio
async def test_tui_hides_active_worker_detail_and_preserves_task_activity(
    tmp_path: Path,
) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    worker_status = {"state": "busy", "stale": False}

    def queues() -> tuple[ManagerQueueView, ...]:
        worker = WorkerQueueView(
            "worker-session",
            "worker:1 → progress UI",
            worker_status["state"],
            100,
            stale=worker_status["stale"],
        )
        task = TaskQueueView(
            "task-1", "Inspect progress", "started", "workers 1/1", workers=(worker,)
        )
        return (ManagerQueueView("master", "workers", (task,)),)

    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None, queues)

    async with tui.run_test(size=(100, 30)):
        rendered = "\n".join(line.text for line in tui.query_one("#task-queues", RichLog).lines)
        assert "Inspect progress  working  workers 1/1" in rendered
        assert "busy" not in rendered
        assert "worker:1" not in rendered

        worker_status.update(state="idle", stale=True)
        tui._sync_manager_queues()
        rendered = "\n".join(line.text for line in tui.query_one("#task-queues", RichLog).lines)
        assert "Inspect progress  working  workers 1/1" in rendered
        assert "idle stale" not in rendered


@pytest.mark.asyncio
async def test_tui_labels_tasks_hidden_by_overflow_instead_of_queue_empty(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    queues = tuple(
        ManagerQueueView(
            f"project-{index}",
            "idle",
            (TaskQueueView(f"task-{index}", "Queued task", "queued", "queued"),),
        )
        for index in range(21)
    )
    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None, lambda: queues)

    async with tui.run_test(size=(100, 30)):
        rendered = "\n".join(line.text for line in tui.query_one("#task-queues", RichLog).lines)

        assert "PROJECT-20  idle" in rendered
        assert "1 task hidden" in rendered
        assert "PROJECT-20  idle\n  └─ queue empty" not in rendered


@pytest.mark.asyncio
async def test_tui_labels_genuinely_empty_manager_as_queue_empty(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    tui = MasterTUI(
        notifications,
        ignore,
        ignore,
        lambda: False,
        lambda: None,
        lambda: (ManagerQueueView("empty", "idle"),),
    )

    async with tui.run_test(size=(100, 30)):
        rendered = "\n".join(line.text for line in tui.query_one("#task-queues", RichLog).lines)

        assert "EMPTY  idle\n  └─ queue empty" in rendered


@pytest.mark.asyncio
async def test_tui_shows_only_reviewed_worker_detail(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    reviewed = WorkerQueueView("reviewed", "worker:reviewed", "reviewing", 100)
    unrelated = WorkerQueueView("unrelated", "worker:unrelated", "busy", 100)
    task = TaskQueueView(
        "task-1",
        "Review result",
        "started",
        "reviewing",
        workers=(reviewed, unrelated),
    )
    queues = (ManagerQueueView("master", "reviewing", (task,)),)
    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None, lambda: queues)

    async with tui.run_test(size=(100, 30)):
        rendered = "\n".join(line.text for line in tui.query_one("#task-queues", RichLog).lines)

        assert "MASTER  reviewing" in rendered
        assert "worker:reviewed  reviewing" in rendered
        assert "worker:unrelated" not in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "activity"),
    [("queued", "queued"), ("started", "waiting"), ("done", "done")],
)
async def test_tui_preserves_status_for_tasks_without_active_workers(
    tmp_path: Path, state: str, activity: str
) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    task = TaskQueueView("task-1", "No active worker", state, activity)
    queues = (ManagerQueueView("master", "idle", (task,)),)
    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None, lambda: queues)

    async with tui.run_test(size=(100, 30)):
        rendered = "\n".join(line.text for line in tui.query_one("#task-queues", RichLog).lines)

        label = "working" if state == "started" else state
        activity_token = activity.casefold().partition(" ")[0]
        if activity_token in TASK_STATUS_PRESENTATIONS:
            assert f"No active worker  {label}" in rendered
            assert f"{label}  {activity}" not in rendered
        else:
            assert f"No active worker  {label}  {activity}" in rendered


@pytest.mark.asyncio
async def test_queue_navigation_is_bounded_and_does_not_capture_input_keys(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    queues = (
        ManagerQueueView(
            "master",
            "workers",
            (
                TaskQueueView("one", "First task", "queued", "queued"),
                TaskQueueView("two", "Second task", "queued", "queued"),
            ),
        ),
    )
    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None, lambda: queues)

    async with tui.run_test(size=(100, 30)) as pilot:
        task_input = tui.query_one("#task-input", AdaptiveComposer)
        await pilot.press("j")
        assert task_input.text == "j"
        assert tui._selected_task == ("master", "one")

        queue = tui.query_one("#task-queues", TaskQueueLog)
        await pilot.press("tab")
        assert queue.has_focus
        await pilot.press("k", "j", "j", "j")
        assert tui._selected_task == ("master", "two")
        await pilot.press("up", "up")
        assert tui._selected_task == ("master", "one")


@pytest.mark.asyncio
async def test_queue_selection_survives_mutations_and_clears_when_empty(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    tasks = [
        TaskQueueView("one", "First task", "queued", "queued"),
        TaskQueueView("two", "Second task", "queued", "queued"),
        TaskQueueView("three", "Third task", "queued", "queued"),
    ]

    def queues() -> tuple[ManagerQueueView, ...]:
        return (ManagerQueueView("master", "workers", tuple(tasks)),)

    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None, queues)

    async with tui.run_test(size=(100, 30)):
        tui.move_queue_selection(1)
        assert tui._selected_task == ("master", "two")

        tasks.pop(0)
        tui._sync_manager_queues()
        assert tui._selected_task == ("master", "two")

        tasks.pop(0)
        tui._sync_manager_queues()
        assert tui._selected_task == ("master", "three")

        tasks.clear()
        tui._sync_manager_queues()
        assert tui._selected_task is None


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["textual-dark", "textual-light"])
async def test_tui_uses_one_theme_background_and_minimal_dividers(
    tmp_path: Path, theme: str
) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None)
    tui.theme = theme

    async with tui.run_test(size=(100, 30)):
        selectors = (
            "#workspace",
            "#stream-pane",
            "#queue-pane",
            "#stream",
            "#task-queues",
            "#task-input",
        )
        backgrounds = {tui.query_one(selector).styles.background for selector in selectors}
        stream = tui.query_one("#stream-pane").styles
        queue = tui.query_one("#queue-pane").styles
        prompt = tui.query_one("#task-input").styles

        assert len(backgrounds) == 1
        assert stream.border_right[0] == "solid"
        assert queue.border_left[0] == queue.border_right[0] == ""
        assert prompt.border_top[0] == "solid"
        assert prompt.border_left[0] == prompt.border_right[0] == ""
        assert prompt.border_bottom[0] == ""
