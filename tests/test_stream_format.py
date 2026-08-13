from __future__ import annotations

import io
from pathlib import Path

import pytest
from textual.widgets import Input, RichLog, Static

from master.core.models import Notification, NotificationLevel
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

    assert rendered.plain == "Lifecycle update"
    assert str(rendered.spans[0].style) == style
    assert notification.project == "alpha"
    assert notification.context_id == "task-1"
    assert notification.created_at == "2026-08-13T12:34:56+00:00"


def test_direct_question_response_uses_theme_foreground() -> None:
    notification = Notification(
        "alpha",
        "The answer follows the terminal theme.",
        use_theme_foreground=True,
    )

    rendered = MasterTUI.format_notification(notification)

    assert rendered.plain == notification.message
    assert rendered.spans == []
    assert rendered.style == ""
    assert "use_theme_foreground" not in notification.to_dict()


def test_non_question_info_keeps_muted_style() -> None:
    rendered = MasterTUI.format_notification(Notification("alpha", "manager started"))

    assert str(rendered.spans[0].style) == "#7b8794"


@pytest.mark.asyncio
async def test_theme_foreground_changes_between_light_and_dark_themes(tmp_path: Path) -> None:
    notifications = NotificationBus(tmp_path / "notifications.jsonl")

    async def ignore(_: object) -> None:
        pass

    tui = MasterTUI(notifications, ignore, ignore, lambda: False, lambda: None)

    async with tui.run_test(size=(100, 30)) as pilot:
        stream = tui.query_one("#stream", RichLog)
        tui.theme = "textual-dark"
        await pilot.pause()
        dark_foreground = stream.styles.color
        tui.theme = "textual-light"
        await pilot.pause()
        light_foreground = stream.styles.color

        assert dark_foreground != light_foreground
        rendered = MasterTUI.format_notification(
            Notification("alpha", "Answer", use_theme_foreground=True)
        )
        assert rendered.spans == []


def test_headless_stream_shows_only_message_bodies() -> None:
    output = io.StringIO()
    renderer = StreamRenderer(output)
    notifications = [
        Notification("alpha", "Started", created_at="2026-08-13T12:34:56+00:00"),
        Notification("beta", "Needs input", NotificationLevel.INPUT, True),
    ]

    renderer.render(notifications)

    assert output.getvalue() == "Started\nNeeds input\n"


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
