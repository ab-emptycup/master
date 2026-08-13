from __future__ import annotations

import io
from pathlib import Path

import pytest
from textual.widgets import Input, RichLog, Static

from master.core.models import InputSource, Notification, NotificationLevel
from master.core.queue import NotificationBus
from master.ui.stream import StreamRenderer
from master.ui.tui import (
    ManagerQueueView,
    MasterTUI,
    TaskQueueView,
    lifecycle_style,
)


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
def test_tui_notifications_show_only_the_styled_message_body(
    level: NotificationLevel, style: str
) -> None:
    notification = Notification(
        "alpha",
        "Lifecycle update",
        level,
        needs_input=level is NotificationLevel.INPUT,
        context_id="task-1",
        created_at="2026-08-13T12:34:56+00:00",
    )

    rendered = MasterTUI.format_notification(notification)

    assert rendered is not None
    assert rendered.plain == "Lifecycle update"
    assert str(rendered.spans[0].style) == style
    assert notification.project == "alpha"
    assert notification.context_id == "task-1"
    assert notification.created_at == "2026-08-13T12:34:56+00:00"


def test_direct_chat_response_is_indented_yellow() -> None:
    notification = Notification(
        "alpha",
        "The answer is readable.\nIt remains aligned.",
        use_theme_foreground=True,
    )

    rendered = MasterTUI.format_notification(notification)

    assert rendered is not None
    assert rendered.plain == "  The answer is readable.\n  It remains aligned."
    assert str(rendered.style) == "#ebcb8b"
    assert notification.to_dict()["use_theme_foreground"] is True


def test_status_update_stays_unindented_and_gray() -> None:
    rendered = MasterTUI.format_notification(Notification("alpha", "Status unchanged"))

    assert rendered is not None
    assert rendered.plain == "Status unchanged"
    assert str(rendered.spans[0].style) == "#7b8794"


@pytest.mark.parametrize(
    "message",
    [
        "manager started",
        "manager acknowledged feedback for task-123",
        "worker:2 started → internal brief",
        "recovered 2 retained worker branches",
        "forwarded 2 feedback items to workers for task-123",
        "worktree retained: master/task-123/1-deadbeef",
        "stashed dirty base changes before task-123: src@stash-id",
    ],
)
def test_tui_hides_internal_manager_worker_and_worktree_events(message: str) -> None:
    assert MasterTUI.format_notification(Notification("alpha", message)) is None


def test_tui_formats_task_update_with_title_indent_icon_and_muted_status() -> None:
    notification = Notification("alpha", "planned 2 worker tasks for task-123")

    rendered = MasterTUI.format_notification(
        notification,
        lambda project, task_id: (
            "Hide internal stream events" if (project, task_id) == ("alpha", "task-123") else None
        ),
    )

    assert rendered is not None
    assert rendered.plain == "  ⚙: Hide internal stream events  planning complete"
    assert "task-123" not in rendered.plain
    assert "master/task-123" not in rendered.plain
    assert str(rendered.spans[-1].style) == "#7b8794"


@pytest.mark.parametrize(
    ("level", "status"),
    [
        (NotificationLevel.SUCCESS, "completed"),
        (NotificationLevel.ERROR, "failed"),
    ],
)
def test_tui_replaces_arbitrary_manager_outcome_with_task_status(
    level: NotificationLevel, status: str
) -> None:
    notification = Notification(
        "alpha",
        "Integrated master/task-123/1-secret from /tmp/internal-worktree",
        level,
    )

    rendered = MasterTUI.format_notification(
        notification,
        lambda project, task_id: "Readable task" if (project, task_id) == ("alpha", "") else None,
    )

    assert rendered is not None
    assert rendered.plain == f"  ⚙: Readable task  {status}"
    assert "task-123" not in rendered.plain
    assert "worktree" not in rendered.plain


def test_tui_hides_arbitrary_manager_outcome_when_task_title_is_ambiguous() -> None:
    notification = Notification(
        "alpha",
        "Integrated master/task-123/1-secret from /tmp/internal-worktree",
        NotificationLevel.SUCCESS,
    )

    rendered = MasterTUI.format_notification(notification, lambda _project, _task_id: None)

    assert rendered is None


def test_tui_preserves_task_question_while_removing_internal_references() -> None:
    notification = Notification(
        "alpha",
        "Should worker:2 keep branch master/task-123/1-secret for task-123?",
        NotificationLevel.INPUT,
        needs_input=True,
        context_id="task-123",
    )

    rendered = MasterTUI.format_notification(
        notification,
        lambda project, task_id: (
            "Readable task" if (project, task_id) == ("alpha", "task-123") else None
        ),
    )

    assert rendered is not None
    assert rendered.plain == "  ⚙: Readable task  Should this task keep the branch for this task?"
    assert "task-123" not in rendered.plain
    assert "master/" not in rendered.plain


def test_tui_keeps_user_facing_manager_message_visible() -> None:
    notification = Notification(
        "alpha",
        "I can make that change.",
        use_theme_foreground=True,
    )

    rendered = MasterTUI.format_notification(notification)

    assert rendered is not None
    assert rendered.plain == "  I can make that change."
    assert str(rendered.style) == "#ebcb8b"


def test_headless_stream_shows_only_message_bodies() -> None:
    output = io.StringIO()
    renderer = StreamRenderer(output)
    notifications = [
        Notification("alpha", "Started", created_at="2026-08-13T12:34:56+00:00"),
        Notification("beta", "Needs input", NotificationLevel.INPUT, True),
    ]

    renderer.render(notifications)

    assert output.getvalue() == "Started\nNeeds input\n"


def test_headless_stream_indents_direct_chat_response() -> None:
    output = io.StringIO()

    StreamRenderer(output).render(
        [Notification("alpha", "First line\nSecond line", use_theme_foreground=True)]
    )

    assert output.getvalue() == "  First line\n  Second line\n"


def test_headless_stream_hides_internal_events_and_relabels_task_updates() -> None:
    output = io.StringIO()
    renderer = StreamRenderer(
        output,
        lambda project, task_id: (
            "Readable task title" if project == "alpha" and task_id in {"", "task-123"} else None
        ),
    )
    notifications = [
        Notification("alpha", "manager started"),
        Notification("alpha", "worker:1 completed → implementation"),
        Notification("alpha", "task task-123 failed: worktree master/task-123/1-secret broke"),
        Notification(
            "alpha",
            "Integrated master/task-123/1-secret from /tmp/internal-worktree",
            NotificationLevel.SUCCESS,
        ),
        Notification("master", "User-visible status"),
    ]

    renderer.render(notifications)

    assert output.getvalue() == (
        "  ⚙: Readable task title  failed\n"
        "  ⚙: Readable task title  completed\n"
        "User-visible status\n"
    )
    assert "task-123" not in output.getvalue()
    assert "worktree" not in output.getvalue()


@pytest.mark.asyncio
async def test_hidden_stream_events_remain_in_notification_history(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    internal = Notification("alpha", "manager started")

    await notifications.publish(internal)

    assert notifications.history == (internal,)
    assert MasterTUI.format_notification(internal) is None


@pytest.mark.asyncio
async def test_tui_labels_typed_input_with_keyboard_prefix(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    submitted: list[str] = []

    async def submit(message: str) -> None:
        submitted.append(message)

    async def ignore_voice(_: bool) -> None:
        pass

    tui = MasterTUI(notifications, submit, ignore_voice, lambda: False, lambda: None)

    async with tui.run_test(size=(100, 30)) as pilot:
        tui.query_one("#task-input", Input).value = "Ship this"
        await pilot.press("enter")
        await pilot.pause()
        lines = tui.query_one("#stream", RichLog).lines

        assert submitted == ["Ship this"]
        assert [line.text for line in lines] == ["⌨: Ship this"]

    restored = NotificationBus(tmp_path / "notifications.jsonl")
    assert len(restored.history) == 1
    assert restored.history[0].input_source is InputSource.TYPED


@pytest.mark.asyncio
async def test_tui_clears_rendered_stream_when_history_is_cleared(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    await notifications.publish(Notification("master", "Existing message"))

    async def submit(message: str) -> None:
        if message == "/clear-stream":
            notifications.clear_history()

    async def ignore_voice(_: bool) -> None:
        pass

    tui = MasterTUI(notifications, submit, ignore_voice, lambda: False, lambda: None)

    async with tui.run_test(size=(100, 30)) as pilot:
        task_input = tui.query_one("#task-input", Input)
        task_input.value = "/clear-stream"
        await pilot.press("enter")
        await pilot.pause()

        assert tui.query_one("#stream", RichLog).lines == []


@pytest.mark.asyncio
async def test_tui_restores_history_once_in_order_and_restores_scroll_position(
    tmp_path: Path,
) -> None:
    path = tmp_path / "notifications.jsonl"
    notifications = NotificationBus(path)
    for index in range(40):
        await notifications.publish(Notification("master", f"message {index}", id=f"id-{index}"))

    async def ignore(_: object) -> None:
        pass

    saved: list[tuple[float, bool]] = []
    tui = MasterTUI(
        NotificationBus(path),
        ignore,
        ignore,
        lambda: False,
        lambda: None,
        stream_position=3.0,
        stream_at_end=False,
        save_stream_position=lambda position, at_end: saved.append((position, at_end)),
    )

    async with tui.run_test(size=(80, 16)) as pilot:
        await pilot.pause()
        stream = tui.query_one("#stream", RichLog)

        assert [line.text for line in stream.lines] == [f"message {index}" for index in range(40)]
        assert stream.scroll_y == 3.0
        stream.scroll_to(y=5.0, animate=False, force=True)

    assert saved[-1] == (5.0, False)


@pytest.mark.parametrize(
    ("status", "style"),
    [
        ("active", "bold #88c0d0"),
        ("planning", "bold #88c0d0"),
        ("workers 1/2", "bold #88c0d0"),
        ("reviewing", "bold #88c0d0"),
        ("queued", "bold #ebcb8b"),
        ("waiting", "bold #ebcb8b"),
        ("done", "bold #a3be8c"),
        ("failed", "bold #bf616a"),
    ],
)
def test_task_lifecycle_styles(status: str, style: str) -> None:
    assert lifecycle_style(status) == style


def test_started_task_uses_activity_style_with_state_fallback() -> None:
    assert lifecycle_style("waiting", "started") == "bold #ebcb8b"
    assert lifecycle_style("manager working", "started") == "bold #88c0d0"


@pytest.mark.asyncio
async def test_pending_panel_keeps_project_context(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    tui = MasterTUI(
        notifications,
        ignore,
        ignore,
        lambda: False,
        lambda: None,
        lambda: (
            ManagerQueueView(
                "alpha",
                "planning",
                (TaskQueueView("task-1", "A task", "started", "planning"),),
            ),
        ),
    )

    async with tui.run_test(size=(100, 30)) as pilot:
        await notifications.publish(
            Notification("alpha", "Choose a target", NotificationLevel.INPUT, True)
        )
        await pilot.pause()

        assert "alpha: Choose a target" in str(tui.query_one("#pending", Static).render())


@pytest.mark.asyncio
async def test_pending_panel_uses_task_title_instead_of_internal_id(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    tui = MasterTUI(
        notifications,
        ignore,
        ignore,
        lambda: False,
        lambda: None,
        lambda: (
            ManagerQueueView(
                "alpha",
                "waiting",
                (TaskQueueView("task-secret", "Readable task", "started", "waiting"),),
            ),
        ),
    )

    async with tui.run_test(size=(100, 30)) as pilot:
        await notifications.publish(
            Notification(
                "alpha",
                "Choose a target",
                NotificationLevel.INPUT,
                True,
                context_id="task-secret",
            )
        )
        await pilot.pause()

        rendered = str(tui.query_one("#pending", Static).render())
        assert "Readable task: Choose a target" in rendered
        assert "task-secret" not in rendered
