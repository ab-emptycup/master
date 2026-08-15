from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, Footer, RichLog, Static, TextArea

from master.core.models import (
    InputSource,
    Notification,
    NotificationLevel,
    ReplyReference,
    VoiceDraft,
)
from master.core.queue import NotificationBus
from master.ui.stream import present_notification

SubmitInput = Callable[[str], Awaitable[None]]
ToggleVoice = Callable[[bool], Awaitable[None]]
VoiceDraftGetter = Callable[[], VoiceDraft | None]
UpdateVoiceDraft = Callable[[str], None]
SubmitVoiceDraft = Callable[[str], Awaitable[None]]
CancelVoiceDraft = Callable[[], Awaitable[None]]
SubmitReferencedInput = Callable[[str, ReplyReference], Awaitable[bool]]
SetReplyReference = Callable[[ReplyReference | None], None]
ReplyReferenceGetter = Callable[[], ReplyReference | None]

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
    "working": "bold #88c0d0",
    "planning": "bold #d08770",
    "workers": "bold #88c0d0",
    "reviewing": "bold #88c0d0",
    "queued": "bold #ebcb8b",
    "waiting": "bold #ebcb8b",
    "done": "bold #a3be8c",
    "completed": "bold #a3be8c",
    "failed": "bold #bf616a",
}

TASK_STATUS_PRESENTATIONS = {
    "working": ("working", LIFECYCLE_STYLES["working"]),
    "started": ("working", LIFECYCLE_STYLES["started"]),
    "done": ("done", LIFECYCLE_STYLES["done"]),
    "completed": ("done", LIFECYCLE_STYLES["completed"]),
    "failed": ("failed", LIFECYCLE_STYLES["failed"]),
    "planning": ("planning", LIFECYCLE_STYLES["planning"]),
    "queued": ("queued", LIFECYCLE_STYLES["queued"]),
}


def safe_display_text(value: object, *, single_line: bool = False) -> str:
    text = ANSI_SEQUENCE.sub("", str(value))
    text = CONTROL_CHARACTER.sub("", text)
    return " ".join(text.split()) if single_line else text


def lifecycle_style(value: str, fallback: str = "") -> str:
    token = safe_display_text(value, single_line=True).casefold().partition(" ")[0]
    fallback_token = safe_display_text(fallback, single_line=True).casefold().partition(" ")[0]
    return LIFECYCLE_STYLES.get(token, LIFECYCLE_STYLES.get(fallback_token, "#7b8794"))


def task_status_presentation(state: str, activity: str = "") -> tuple[str, str]:
    state_token = safe_display_text(state, single_line=True).casefold().partition(" ")[0]
    activity_token = safe_display_text(activity, single_line=True).casefold().partition(" ")[0]
    if activity_token == "planning" and state_token == "queued":
        state_token = activity_token
    return TASK_STATUS_PRESENTATIONS.get(
        state_token,
        (state_token or "unknown", lifecycle_style(state_token)),
    )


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
    hidden_task_count: int = 0


@dataclass(frozen=True, slots=True)
class SessionTailView:
    state: str
    text: str = ""


class AdaptiveComposer(TextArea):
    @dataclass
    class Submitted(Message):
        text_area: AdaptiveComposer
        value: str

        @property
        def control(self) -> AdaptiveComposer:
            return self.text_area

    def __init__(self, *, placeholder: str, id: str) -> None:
        super().__init__(
            id=id,
            placeholder=placeholder,
            soft_wrap=True,
            compact=True,
            show_line_numbers=False,
            highlight_cursor_line=False,
        )

    async def _on_key(self, event: events.Key) -> None:
        if event.key in {"up", "down"} and (not self.text or self.app.voice_draft() is not None):
            event.stop()
            event.prevent_default()
            assert isinstance(self.app, MasterTUI)
            self.app.move_stream_selection(-1 if event.key == "up" else 1)
            return
        if (
            event.key == "right"
            and not self.selected_text
            and self.cursor_location == self.document.end
        ):
            assert isinstance(self.app, MasterTUI)
            if self.app.attach_selected_stream_message():
                event.stop()
                event.prevent_default()
                return
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self, self.text))
            return
        if event.key == "shift+enter":
            event.stop()
            event.prevent_default()
            self.replace("\n", *self.selection, maintain_selection_offset=False)
            return
        await super()._on_key(event)


class TaskQueueLog(RichLog):
    can_focus = True
    BINDINGS = [
        Binding("up", "move(-1)", "Previous task", show=False),
        Binding("k", "move(-1)", "Previous task", show=False),
        Binding("down", "move(1)", "Next task", show=False),
        Binding("j", "move(1)", "Next task", show=False),
        Binding("home", "first", "First task", show=False),
        Binding("end", "last", "Last task", show=False),
    ]

    def action_move(self, offset: int) -> None:
        assert isinstance(self.app, MasterTUI)
        self.app.move_queue_selection(offset)

    def action_first(self) -> None:
        assert isinstance(self.app, MasterTUI)
        self.app.move_queue_selection(first=True)

    def action_last(self) -> None:
        assert isinstance(self.app, MasterTUI)
        self.app.move_queue_selection(last=True)

    def on_focus(self) -> None:
        assert isinstance(self.app, MasterTUI)
        self.app.render_manager_queues()

    def on_blur(self) -> None:
        assert isinstance(self.app, MasterTUI)
        self.app.render_manager_queues()


class MasterTUI(App[None]):
    CSS = """
    Screen {
        background: $background;
        color: $text;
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

    #reply-reference {
        display: none;
        height: auto;
        margin: 0;
        padding: 0 1;
        border-left: thick $primary;
        color: $text-muted;
    }

    #reply-reference-text {
        width: 1fr;
    }

    #remove-reference {
        min-width: 8;
        height: 1;
        padding: 0 1;
        border: none;
        background: $background;
        color: $text-muted;
    }

    #task-queues {
        height: 2fr;
        overflow-x: hidden;
    }

    #task-input {
        height: auto;
        min-height: 2;
        max-height: 10;
        margin: 0;
        padding: 0 1;
        background: $background;
        color: $text;
        border: none;
        border-top: solid $primary-muted;
        overflow-y: auto;
        scrollbar-size-vertical: 1;
    }

    #task-input:focus {
        border: none;
        border-top: solid $primary;
    }

    Footer {
        background: $background;
        color: $text-muted;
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
        show_task_updates: Callable[[], bool] | None = None,
        submit_referenced_input: SubmitReferencedInput | None = None,
        set_reply_reference: SetReplyReference | None = None,
        reply_reference: ReplyReferenceGetter | None = None,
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
        self.show_task_updates = show_task_updates or (lambda: False)
        self.submit_referenced_input = submit_referenced_input
        self.set_reply_reference = set_reply_reference or (lambda _: None)
        self.reply_reference = reply_reference or (lambda: None)
        self._notification_task: asyncio.Task[None] | None = None
        self._queue_snapshot: tuple[ManagerQueueView, ...] | None = None
        self._rendered_ids: set[str] = set()
        self._saved_stream_position: tuple[float, bool] | None = None
        self._stream_position_restored = False
        self._stream: RichLog | None = None
        self._history_revision = notifications.history_revision
        self._displayed_voice_draft: str | None = None
        self._queue_entries: tuple[tuple[str, TaskQueueView], ...] = ()
        self._selected_task: tuple[str, str] | None = None
        self._stream_entries: list[Notification] = []
        self._selected_stream_id: str | None = None
        self._reply_reference: ReplyReference | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="workspace"):
            with Vertical(id="stream-pane"):
                yield Static("STREAM", classes="section-heading")
                yield RichLog(id="stream", wrap=True, highlight=False, markup=False)
                yield Static(id="pending")
                with Horizontal(id="reply-reference"):
                    yield Static(id="reply-reference-text")
                    yield Button("Remove", id="remove-reference", compact=True)
                yield AdaptiveComposer(
                    placeholder="Give master a task, feedback, or answer...", id="task-input"
                )
            with Vertical(id="queue-pane"):
                yield Static("QUEUE", classes="section-heading")
                yield TaskQueueLog(id="task-queues", wrap=True, highlight=False, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        stream = self.query_one("#stream", RichLog)
        self._stream = stream
        stream.auto_scroll = self.stream_at_end
        self._render_stream()
        self._notification_task = asyncio.create_task(self._notification_loop())
        self.set_interval(0.5, self._sync_status)
        self._sync_status()
        self.call_after_refresh(self._restore_stream_position)
        self.query_one("#task-input", AdaptiveComposer).focus()

    def on_unmount(self) -> None:
        self._persist_stream_position(detaching=True)
        if self._notification_task is not None:
            self._notification_task.cancel()

    async def on_adaptive_composer_submitted(
        self, event: AdaptiveComposer.Submitted
    ) -> None:
        text = event.value.strip()
        if not text:
            return
        reference = self._reply_reference
        if self.voice_draft() is not None and self.submit_voice_draft is not None:
            if reference is None:
                await self.submit_voice_draft(text)
            else:
                await self.submit_voice_draft(text, reference)  # type: ignore[call-arg]
                self.clear_reply_reference()
            event.text_area.clear()
            self._displayed_voice_draft = None
            return
        await self.notifications.publish(
            Notification(
                "master",
                text,
                input_source=InputSource.TYPED,
                data={"reply_reference": reference.to_dict()} if reference else {},
            )
        )
        self._persist_stream_position()
        submitted = (
            await self.submit_referenced_input(text, reference)
            if reference is not None and self.submit_referenced_input is not None
            else await self.submit_input(text)
        )
        if reference is None or submitted is not False:
            event.text_area.clear()
            self.clear_reply_reference()
        self._sync_stream_history()

    async def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id != "task-input":
            return
        value = event.text_area.text
        if self.voice_draft() is not None:
            self.update_voice_draft(value)
            self._displayed_voice_draft = value
            return
        if not value.endswith("vv"):
            return
        end = event.text_area.document.end
        event.text_area.replace(
            "", (end[0], end[1] - 2), end, maintain_selection_offset=False
        )
        await self.action_toggle_voice()

    def action_request_quit(self) -> None:
        self._persist_stream_position()
        self.query_one("#task-input", AdaptiveComposer).disabled = True
        self.request_stop()

    async def action_toggle_voice(self) -> None:
        try:
            await self.toggle_voice(not self.voice_enabled())
        except RuntimeError as exc:
            self._write_stream_error("VOICE", str(exc))
        self._sync_status()

    async def action_clear_all_tasks(self) -> None:
        focused = self.focused
        if isinstance(focused, AdaptiveComposer) and focused.selected_text:
            focused.action_copy()
            return
        await self.submit_input("/clear-tasks")

    async def action_cancel_voice_draft(self) -> None:
        if self.voice_draft() is None or self.cancel_voice_draft is None:
            return
        await self.cancel_voice_draft()
        self.query_one("#task-input", AdaptiveComposer).clear()
        self._displayed_voice_draft = None

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "remove-reference":
            self.clear_reply_reference()

    def move_stream_selection(self, offset: int) -> None:
        if not self._stream_entries:
            return
        ids = [notification.id for notification in self._stream_entries]
        try:
            index = ids.index(self._selected_stream_id)
        except ValueError:
            index = len(ids) if offset < 0 else -1
        target = max(0, min(len(ids) - 1, index + offset))
        if self._selected_stream_id != ids[target]:
            self._selected_stream_id = ids[target]
            self._render_stream()

    def attach_selected_stream_message(self) -> bool:
        notification = next(
            (item for item in self._stream_entries if item.id == self._selected_stream_id), None
        )
        if notification is None:
            return False
        self._reply_reference = ReplyReference.from_notification(notification)
        self.set_reply_reference(self._reply_reference)
        self._sync_reply_reference()
        return True

    def clear_reply_reference(self) -> None:
        if self._reply_reference is None:
            return
        self._reply_reference = None
        self.set_reply_reference(None)
        self._sync_reply_reference()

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
        rendered = self.format_notification(
            notification, self._task_title, self.show_task_updates()
        )
        if rendered is not None:
            stream.auto_scroll = (
                stream.is_vertical_scroll_end
                if self._stream_position_restored
                else self.stream_at_end
            )
            self._stream_entries.append(notification)
            stream.write(self._selected_notification_text(notification, rendered))

    def _render_stream(self) -> None:
        stream = self.query_one("#stream", RichLog)
        self._rendered_ids.clear()
        self._stream_entries.clear()
        stream.clear()
        for notification in self.notifications.history:
            self._write_notification(stream, notification)

    def _selected_notification_text(self, notification: Notification, rendered: Text) -> Text:
        if notification.id != self._selected_stream_id:
            return rendered
        selected = Text.assemble(("▶ ", "bold #88c0d0"), rendered)
        selected.stylize("reverse", 2, len(selected))
        return selected

    def _sync_reply_reference(self) -> None:
        container = self.query_one("#reply-reference", Horizontal)
        text = self.query_one("#reply-reference-text", Static)
        if self._reply_reference is None:
            container.display = False
            text.update("")
            return
        reference = self._reply_reference
        label = reference.author or reference.worker_id or reference.project
        preview = safe_display_text(reference.message, single_line=True)
        text.update(f"Replying to {label}: {preview}  ")
        container.display = True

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
        if self._reply_reference != self.reply_reference():
            self._reply_reference = self.reply_reference()
            self._sync_reply_reference()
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
        selected_id = self._selected_stream_id
        self._render_stream()
        if selected_id not in {notification.id for notification in self._stream_entries}:
            self._selected_stream_id = None
        stream = self.query_one("#stream", RichLog)
        stream.auto_scroll = True
        stream.scroll_end(animate=False, force=True)
        self._persist_stream_position()

    def _sync_voice_composer(self) -> None:
        draft = self.voice_draft()
        widget = self.query_one("#task-input", AdaptiveComposer)
        if draft is None:
            if (
                self._displayed_voice_draft is not None
                and widget.text == self._displayed_voice_draft
            ):
                widget.clear()
            self._displayed_voice_draft = None
            widget.placeholder = "Give master a task, feedback, or answer..."
            return
        if widget.text in {"", self._displayed_voice_draft or ""} and widget.text != draft.text:
            widget.load_text(draft.text)
            widget.cursor_location = widget.document.end
        self._displayed_voice_draft = widget.text
        widget.placeholder = "Voice draft — Enter send · Esc cancel"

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

    @staticmethod
    def _queue_structure_key(managers: tuple[ManagerQueueView, ...]) -> tuple:
        return tuple(
            (
                m.project,
                m.status,
                tuple(
                    (
                        t.id, t.title, t.state, t.activity, t.feedback,
                        tuple((w.id, w.state, w.stale) for w in t.workers),
                    )
                    for t in m.tasks
                ),
            )
            for m in managers
        )

    @staticmethod
    def prioritized_manager_queues(
        managers: tuple[ManagerQueueView, ...],
    ) -> tuple[ManagerQueueView, ...]:
        limit = 20
        priority = {"started": 0, "queued": 1, "done": 2, "failed": 3, "cancelled": 3}
        tasks = [
            tuple(sorted(manager.tasks, key=lambda task: priority.get(task.state, 2)))
            for manager in managers
        ]
        indices = [index for index, manager_tasks in enumerate(tasks) if manager_tasks]
        remaining = min(limit, sum(len(manager_tasks) for manager_tasks in tasks))
        allocations = [0] * len(managers)

        while remaining and indices:
            share, extra = divmod(remaining, len(indices))
            for position, index in enumerate(indices):
                allocation = min(len(tasks[index]) - allocations[index], share + (position < extra))
                allocations[index] += allocation
                remaining -= allocation
            indices = [index for index in indices if allocations[index] < len(tasks[index])]

        return tuple(
            ManagerQueueView(
                manager.project,
                manager.status,
                tasks[index][: allocations[index]],
                len(tasks[index]) - allocations[index],
            )
            for index, manager in enumerate(managers)
        )

    def _sync_manager_queues(self) -> None:
        managers = self.prioritized_manager_queues(self.manager_queues())
        selection_changed = self._reconcile_queue_selection(managers)
        structure_changed = self._queue_snapshot is None or managers != self._queue_snapshot
        if structure_changed or selection_changed:
            self._queue_snapshot = managers
            self.render_manager_queues()
        else:
            self._queue_snapshot = managers

    def _reconcile_queue_selection(self, managers: tuple[ManagerQueueView, ...]) -> bool:
        old_entries = self._queue_entries
        old_selection = self._selected_task
        old_index = next(
            (
                index
                for index, (project, task) in enumerate(old_entries)
                if (project, task.id) == old_selection
            ),
            0,
        )
        self._queue_entries = tuple(
            (manager.project, task) for manager in managers for task in manager.tasks
        )
        keys = tuple((project, task.id) for project, task in self._queue_entries)
        if old_selection in keys:
            self._selected_task = old_selection
        elif keys:
            self._selected_task = keys[min(old_index, len(keys) - 1)]
        else:
            self._selected_task = None
        return self._selected_task != old_selection

    def move_queue_selection(
        self, offset: int = 0, *, first: bool = False, last: bool = False
    ) -> None:
        if not self._queue_entries:
            return
        keys = tuple((project, task.id) for project, task in self._queue_entries)
        try:
            index = keys.index(self._selected_task)
        except ValueError:
            index = 0
        target = (
            0 if first else len(keys) - 1 if last else max(0, min(len(keys) - 1, index + offset))
        )
        if keys[target] == self._selected_task:
            return
        self._selected_task = keys[target]
        self.render_manager_queues()

    def render_manager_queues(self) -> None:
        managers = self._queue_snapshot or ()
        self._queue_snapshot = managers
        log = self.query_one("#task-queues", TaskQueueLog)
        log.auto_scroll = False
        log.clear()
        selected_line: int | None = None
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
            if not manager.tasks and not manager.hidden_task_count:
                log.write(Text("  └─ queue empty", style="#5f6b78"))
                continue
            for task in manager.tasks:
                status, state_style = task_status_presentation(task.state, task.activity)
                selected = (manager.project, task.id) == self._selected_task
                if selected:
                    selected_line = len(log.lines)
                marker = "▶ " if selected else "  "
                title_style = "bold reverse" if selected and log.has_focus else "bold"
                activity_token = safe_display_text(
                    task.activity, single_line=True
                ).casefold().partition(" ")[0]
                activity_redundant = activity_token in TASK_STATUS_PRESENTATIONS
                parts: list[tuple[str, str]] = [
                    (marker, "bold #88c0d0" if selected else "#4c566a"),
                    ("├─ ", "#4c566a"),
                    (safe_display_text(task.title, single_line=True), title_style),
                    (f"  {status}", state_style),
                ]
                if not activity_redundant:
                    parts.append((
                        f"  {safe_display_text(task.activity, single_line=True)}",
                        lifecycle_style(task.activity, task.state),
                    ))
                log.write(Text.assemble(*parts)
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
                for worker in task.workers:
                    if worker.state != "reviewing":
                        continue
                    log.write(
                        Text.assemble(
                            ("     └─ ", "#4c566a"),
                            (safe_display_text(worker.assignment, single_line=True), "bold"),
                            ("  reviewing", lifecycle_style("reviewing")),
                        )
                    )
            if manager.hidden_task_count:
                count = manager.hidden_task_count
                noun = "task" if count == 1 else "tasks"
                log.write(Text(f"  └─ {count} {noun} hidden", style="#5f6b78"))
            log.write("")
        if selected_line is not None:
            log.scroll_to(y=selected_line, animate=False, force=True)

    def _write_stream_error(self, _speaker: str, message: str) -> None:
        self.query_one("#stream", RichLog).write(
            Text(safe_display_text(message), style="bold #bf616a")
        )

    @staticmethod
    def format_notification(
        notification: Notification,
        task_title_lookup: Callable[[str, str], str | None] | None = None,
        show_task_updates: bool = False,
    ) -> Text | None:
        presentation = present_notification(
            notification, task_title_lookup, show_task_updates
        )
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
