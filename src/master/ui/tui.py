from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Footer, Input, RichLog, Static

from master.core.models import InputSource, Notification, NotificationLevel, VoiceDraft
from master.core.queue import NotificationBus
from master.ui.stream import present_notification

SubmitInput = Callable[[str], Awaitable[None]]
ToggleVoice = Callable[[bool], Awaitable[None]]
VoiceDraftGetter = Callable[[], VoiceDraft | None]
UpdateVoiceDraft = Callable[[str], None]
SubmitVoiceDraft = Callable[[str], Awaitable[None]]
CancelVoiceDraft = Callable[[], Awaitable[None]]

ANSI_SEQUENCE = re.compile(r"\x1b(?:\][^\x07]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])")
CONTROL_CHARACTER = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

NOTIFICATION_STYLES = {
    NotificationLevel.INFO: "#7b8794",
    NotificationLevel.ACTIVE: "bold #88c0d0",
    NotificationLevel.PENDING: "bold #ebcb8b",
    NotificationLevel.SUCCESS: "bold #a3be8c",
    NotificationLevel.DECISION: "#a3be8c",
    NotificationLevel.WARNING: "bold #d08770",
    NotificationLevel.INPUT: "bold #ebcb8b",
    NotificationLevel.ERROR: "bold #bf616a",
}

LIFECYCLE_STYLES = {
    "active": "bold #88c0d0",
    "started": "bold #88c0d0",
    "planning": "bold #88c0d0",
    "workers": "bold #88c0d0",
    "reviewing": "bold #88c0d0",
    "queued": "bold #ebcb8b",
    "waiting": "bold #ebcb8b",
    "done": "bold #a3be8c",
    "failed": "bold #bf616a",
}


def safe_display_text(value: object, *, single_line: bool = False) -> str:
    text = ANSI_SEQUENCE.sub("", str(value))
    text = CONTROL_CHARACTER.sub("", text)
    return " ".join(text.split()) if single_line else text


def lifecycle_style(value: str, fallback: str = "") -> str:
    token = safe_display_text(value, single_line=True).casefold().partition(" ")[0]
    fallback_token = safe_display_text(fallback, single_line=True).casefold().partition(" ")[0]
    return LIFECYCLE_STYLES.get(token, LIFECYCLE_STYLES.get(fallback_token, "#7b8794"))


@dataclass(frozen=True, slots=True)
class TaskQueueView:
    id: str
    title: str
    state: str
    activity: str
    feedback: tuple[tuple[str, str], ...] = ()
    workers: tuple[WorkerQueueView, ...] = ()


@dataclass(frozen=True, slots=True)
class WorkerQueueView:
    id: str
    assignment: str
    state: str
    token_count: int
    stale: bool = False


@dataclass(frozen=True, slots=True)
class ManagerQueueView:
    project: str
    status: str
    tasks: tuple[TaskQueueView, ...] = ()


class MasterTUI(App[None]):
    CSS = """
    Screen {
        background: $background;
        color: $text;
    }

    #titlebar {
        height: 2;
        padding: 0 2;
        background: $background;
        color: $primary;
        text-style: bold;
        content-align: left middle;
        border-bottom: solid $primary-muted;
    }

    #workspace {
        height: 1fr;
        background: $background;
    }

    #stream-pane {
        width: 3fr;
        min-width: 40;
        background: $background;
        border-right: solid $primary-muted;
        padding: 0 1 1 1;
    }

    #queue-pane {
        width: 2fr;
        min-width: 34;
        background: $background;
        padding: 0 1 1 1;
    }

    .section-heading {
        height: 2;
        background: $background;
        color: $text-muted;
        text-style: bold;
        content-align: left middle;
    }

    RichLog {
        background: $background;
        scrollbar-color: $primary-muted;
        scrollbar-background: $background;
    }

    #pending {
        display: none;
        height: auto;
        max-height: 8;
        margin: 0 0 1 0;
        padding: 0 1;
        background: $background;
        color: $warning;
        border-left: thick $warning;
    }

    #task-queues {
        height: 1fr;
        overflow-x: hidden;
    }

    #task-input {
        height: 3;
        margin: 0;
        padding: 0 1;
        background: $background;
        color: $text;
        border: none;
        border-top: solid $primary-muted;
    }

    #task-input:focus {
        border: none;
        border-top: solid $primary;
    }

    Footer {
        background: $background;
        color: $text-muted;
        border-top: solid $primary-muted;
    }
    """

    BINDINGS = [
        Binding("ctrl+q", "request_quit", "Quit", priority=True),
        Binding("ctrl+c", "request_quit", "Quit", show=False, priority=True),
        Binding("super+c", "clear_all_tasks", "Clear all", priority=True),
        Binding("escape", "cancel_voice_draft", "Cancel voice draft", show=False),
    ]

    def __init__(
        self,
        notifications: NotificationBus,
        submit_input: SubmitInput,
        toggle_voice: ToggleVoice,
        voice_enabled: Callable[[], bool],
        request_stop: Callable[[], None],
        manager_queues: Callable[[], tuple[ManagerQueueView, ...]] | None = None,
        stream_position: float | None = None,
        stream_at_end: bool = True,
        save_stream_position: Callable[[float, bool], None] | None = None,
        voice_draft: VoiceDraftGetter | None = None,
        update_voice_draft: UpdateVoiceDraft | None = None,
        submit_voice_draft: SubmitVoiceDraft | None = None,
        cancel_voice_draft: CancelVoiceDraft | None = None,
    ) -> None:
        super().__init__()
        self.notifications = notifications
        self.submit_input = submit_input
        self.toggle_voice = toggle_voice
        self.voice_enabled = voice_enabled
        self.request_stop = request_stop
        self.manager_queues = manager_queues or (lambda: ())
        self.stream_position = stream_position
        self.stream_at_end = stream_at_end
        self.save_stream_position = save_stream_position
        self.voice_draft = voice_draft or (lambda: None)
        self.update_voice_draft = update_voice_draft or (lambda _: None)
        self.submit_voice_draft = submit_voice_draft
        self.cancel_voice_draft = cancel_voice_draft
        self._notification_task: asyncio.Task[None] | None = None
        self._queue_snapshot: tuple[ManagerQueueView, ...] | None = None
        self._rendered_ids: set[str] = set()
        self._saved_stream_position: tuple[float, bool] | None = None
        self._stream_position_restored = False
        self._stream: RichLog | None = None
        self._history_revision = notifications.history_revision
        self._displayed_voice_draft: str | None = None

    def compose(self) -> ComposeResult:
        title = "MASTER  /  ORCHESTRATOR CONSOLE                        vv  voice"
        yield Static(title, id="titlebar")
        with Horizontal(id="workspace"):
            with Vertical(id="stream-pane"):
                yield Static("MASTER STREAM", classes="section-heading")
                yield RichLog(id="stream", wrap=True, highlight=False, markup=False)
                yield Static(id="pending")
                yield Input(
                    placeholder="Give master a task, feedback, or answer...", id="task-input"
                )
            with Vertical(id="queue-pane"):
                yield Static("MANAGER TASK QUEUES", classes="section-heading")
                yield RichLog(id="task-queues", wrap=True, highlight=False, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        stream = self.query_one("#stream", RichLog)
        self._stream = stream
        stream.auto_scroll = self.stream_at_end
        for notification in self.notifications.history:
            self._write_notification(stream, notification)
        self._notification_task = asyncio.create_task(self._notification_loop())
        self.set_interval(0.5, self._sync_status)
        self._sync_status()
        self.call_after_refresh(self._restore_stream_position)
        self.query_one("#task-input", Input).focus()

    def on_unmount(self) -> None:
        self._persist_stream_position(detaching=True)
        if self._notification_task is not None:
            self._notification_task.cancel()

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        event.input.clear()
        if self.voice_draft() is not None and self.submit_voice_draft is not None:
            await self.submit_voice_draft(text)
            self._displayed_voice_draft = None
            return
        await self.notifications.publish(
            Notification("master", text, input_source=InputSource.TYPED)
        )
        self._persist_stream_position()
        await self.submit_input(text)
        self._sync_stream_history()

    async def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "task-input":
            return
        if self.voice_draft() is not None:
            self.update_voice_draft(event.value)
            self._displayed_voice_draft = event.value
            return
        if not event.value.endswith("vv"):
            return
        event.input.value = event.value[:-2]
        await self.action_toggle_voice()

    def action_request_quit(self) -> None:
        self._persist_stream_position()
        self.query_one("#task-input", Input).disabled = True
        self.query_one("#titlebar", Static).update("MASTER  /  SHUTTING DOWN")
        self.request_stop()

    async def action_toggle_voice(self) -> None:
        try:
            await self.toggle_voice(not self.voice_enabled())
        except RuntimeError as exc:
            self._write_stream_error("VOICE", str(exc))
        self._sync_status()

    async def action_clear_all_tasks(self) -> None:
        focused = self.focused
        if isinstance(focused, Input) and focused.selected_text:
            focused.action_copy()
            return
        await self.submit_input("/clear-tasks")

    async def action_cancel_voice_draft(self) -> None:
        if self.voice_draft() is None or self.cancel_voice_draft is None:
            return
        await self.cancel_voice_draft()
        self.query_one("#task-input", Input).clear()
        self._displayed_voice_draft = None

    async def _notification_loop(self) -> None:
        while True:
            batch = await self.notifications.next_batch(0.05)
            self._sync_stream_history()
            history_ids = {notification.id for notification in self.notifications.history}
            for notification in batch:
                if notification.id in history_ids:
                    self._write_notification(self.query_one("#stream", RichLog), notification)
            self._sync_pending()

    def _write_notification(self, stream: RichLog, notification: Notification) -> None:
        if notification.id in self._rendered_ids:
            return
        self._rendered_ids.add(notification.id)
        rendered = self.format_notification(notification, self._task_title)
        if rendered is not None:
            stream.write(rendered)

    def _restore_stream_position(self) -> None:
        stream = self.query_one("#stream", RichLog)
        if self.stream_at_end:
            stream.scroll_end(animate=False, force=True)
        elif self.stream_position is not None:
            stream.scroll_to(y=self.stream_position, animate=False, force=True)
        self._saved_stream_position = (float(stream.scroll_y), self.stream_at_end)
        self._stream_position_restored = True

    def _persist_stream_position(self, detaching: bool = False) -> None:
        if (
            self.save_stream_position is None
            or not self._stream_position_restored
            or self._stream is None
        ):
            return
        stream = self._stream
        at_end = stream.is_vertical_scroll_end
        if detaching and self._saved_stream_position is not None:
            at_end = self._saved_stream_position[1]
        position = (float(stream.scroll_y), at_end)
        if position == self._saved_stream_position:
            return
        self._saved_stream_position = position
        stream.auto_scroll = position[1]
        self.save_stream_position(*position)

    def _sync_status(self) -> None:
        self._sync_stream_history()
        self._sync_pending()
        self._sync_manager_queues()
        self._sync_voice_composer()
        self._persist_stream_position()

    def _sync_stream_history(self) -> None:
        if self._history_revision == self.notifications.history_revision:
            return
        self._history_revision = self.notifications.history_revision
        self._rendered_ids.clear()
        stream = self.query_one("#stream", RichLog)
        stream.clear()
        stream.auto_scroll = True
        stream.scroll_end(animate=False, force=True)
        self._persist_stream_position()

    def _sync_voice_composer(self) -> None:
        draft = self.voice_draft()
        widget = self.query_one("#task-input", Input)
        if draft is None:
            if (
                self._displayed_voice_draft is not None
                and widget.value == self._displayed_voice_draft
            ):
                widget.clear()
            self._displayed_voice_draft = None
            widget.placeholder = "Give master a task, feedback, or answer..."
            state = "ON" if self.voice_enabled() else "OFF"
            self.query_one("#titlebar", Static).update(
                f"MASTER  /  ORCHESTRATOR CONSOLE                  MIC {state}  vv toggle"
            )
            return
        if widget.value in {"", self._displayed_voice_draft or ""} and widget.value != draft.text:
            widget.value = draft.text
            widget.cursor_position = len(draft.text)
        self._displayed_voice_draft = widget.value
        widget.placeholder = "Voice draft — Enter send · Esc cancel"
        self.query_one("#titlebar", Static).update(
            f"MASTER  /  MIC {draft.status.value.upper()}"
            "                        Enter send · Esc cancel"
        )

    def _sync_pending(self) -> None:
        pending = tuple(
            (notification, presentation)
            for notification in self.notifications.pending
            if (presentation := present_notification(notification, self._task_title)) is not None
        )
        widget = self.query_one("#pending", Static)
        if not pending:
            widget.display = False
            widget.update("")
            return
        widget.display = True
        text = Text(f"PENDING ({len(pending)})\n", style="bold #ebcb8b")
        for index, (notification, presentation) in enumerate(pending):
            if index:
                text.append("\n")
            label = presentation.task_title or notification.project
            text.append(f"{safe_display_text(label, single_line=True)}: ", style="bold")
            text.append(safe_display_text(presentation.message))
        widget.update(text)

    def _task_title(self, project: str, task_id: str) -> str | None:
        for manager in self.manager_queues():
            if manager.project != project:
                continue
            if not task_id:
                terminal = [task for task in manager.tasks if task.state in {"done", "failed"}]
                return terminal[0].title if len(terminal) == 1 else None
            for task in manager.tasks:
                if task.id == task_id:
                    return task.title
        return None

    def _sync_manager_queues(self) -> None:
        managers = self.manager_queues()
        if managers == self._queue_snapshot:
            return
        self._queue_snapshot = managers
        log = self.query_one("#task-queues", RichLog)
        log.clear()
        for manager in managers:
            status_style = lifecycle_style(manager.status)
            log.write(
                Text.assemble(
                    (
                        safe_display_text(manager.project, single_line=True).upper(),
                        "bold #81a1c1",
                    ),
                    (f"  {manager.status}", status_style),
                )
            )
            if not manager.tasks:
                log.write(Text("  └─ queue empty", style="#5f6b78"))
                continue
            for task in manager.tasks:
                status = task.activity
                state_style = lifecycle_style(status, task.state)
                if task.workers:
                    worker = task.workers[0]
                    status = f"{worker.state}{' stale' if worker.stale else ''}"
                    state_style = "bold #d08770" if worker.stale else lifecycle_style(worker.state)
                log.write(
                    Text.assemble(
                        ("  ├─ ", "#4c566a"),
                        (safe_display_text(task.title, single_line=True), "bold"),
                        (f"  {safe_display_text(status, single_line=True)}", state_style),
                    )
                )
                for feedback_status, feedback_text in task.feedback:
                    if feedback_status in {"manager", "worker"}:
                        continue
                    status = {"received": "feedback received"}.get(feedback_status, "feedback")
                    log.write(
                        Text.assemble(
                            (f"     {status}: ", "bold"),
                            safe_display_text(feedback_text, single_line=True),
                        )
                    )
            log.write("")

    def _write_stream_error(self, _speaker: str, message: str) -> None:
        self.query_one("#stream", RichLog).write(
            Text(safe_display_text(message), style="bold #bf616a")
        )

    @staticmethod
    def format_notification(
        notification: Notification,
        task_title_lookup: Callable[[str, str], str | None] | None = None,
    ) -> Text | None:
        presentation = present_notification(notification, task_title_lookup)
        if presentation is None:
            return None
        message = safe_display_text(presentation.message)
        if notification.input_source is InputSource.TYPED:
            return Text.assemble(("⌨: ", "bold #88c0d0"), message)
        if notification.input_source is InputSource.VOICE:
            return Text.assemble(("🎙: ", "bold #88c0d0"), message)
        if presentation.task_title is not None:
            return Text.assemble(
                ("  ⚙: ", "bold #7b8794"),
                (safe_display_text(presentation.task_title, single_line=True), "bold"),
                (f"  {message}", "#7b8794"),
            )
        if notification.use_theme_foreground:
            return Text("  " + message.replace("\n", "\n  "), style="#ebcb8b")
        return Text.assemble(
            (
                message,
                NOTIFICATION_STYLES[notification.level],
            )
        )
