from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Footer, RichLog, Static, TextArea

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


@dataclass(frozen=True, slots=True)
class SessionTailView:
    state: str
    text: str = ""


SessionTailGetter = Callable[[str], Awaitable[SessionTailView]]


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
        height: 2fr;
        overflow-x: hidden;
    }

    #session-tail {
        height: 1fr;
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
        session_tail: SessionTailGetter | None = None,
        show_task_updates: Callable[[], bool] | None = None,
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
        self.session_tail = session_tail
        self.show_task_updates = show_task_updates or (lambda: False)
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
        self._selected_worker_id: str | None = None
        self._session_tail_task: asyncio.Task[None] | None = None
        self._session_tail_view = SessionTailView("unavailable")
        self._session_tail_loaded_at = 0.0

    def compose(self) -> ComposeResult:
        title = "MASTER  /  ORCHESTRATOR CONSOLE                        vv  voice"
        yield Static(title, id="titlebar")
        with Horizontal(id="workspace"):
            with Vertical(id="stream-pane"):
                yield Static("STREAM", classes="section-heading")
                yield RichLog(id="stream", wrap=True, highlight=False, markup=False)
                yield Static(id="pending")
                yield AdaptiveComposer(
                    placeholder="Give master a task, feedback, or answer...", id="task-input"
                )
            with Vertical(id="queue-pane"):
                yield Static("QUEUE", classes="section-heading")
                yield TaskQueueLog(id="task-queues", wrap=True, highlight=False, markup=False)
                yield Static("WORKER SESSION TAIL", classes="section-heading")
                yield RichLog(id="session-tail", wrap=True, highlight=False, markup=False)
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
        self.query_one("#task-input", AdaptiveComposer).focus()

    def on_unmount(self) -> None:
        self._persist_stream_position(detaching=True)
        if self._notification_task is not None:
            self._notification_task.cancel()
        if self._session_tail_task is not None:
            self._session_tail_task.cancel()

    async def on_adaptive_composer_submitted(
        self, event: AdaptiveComposer.Submitted
    ) -> None:
        text = event.value.strip()
        if not text:
            return
        event.text_area.clear()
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
        widget = self.query_one("#task-input", AdaptiveComposer)
        if draft is None:
            if (
                self._displayed_voice_draft is not None
                and widget.text == self._displayed_voice_draft
            ):
                widget.clear()
            self._displayed_voice_draft = None
            widget.placeholder = "Give master a task, feedback, or answer..."
            state = "ON" if self.voice_enabled() else "OFF"
            self.query_one("#titlebar", Static).update(
                f"MASTER  /  ORCHESTRATOR CONSOLE                  MIC {state}  vv toggle"
            )
            return
        if widget.text in {"", self._displayed_voice_draft or ""} and widget.text != draft.text:
            widget.load_text(draft.text)
            widget.cursor_location = widget.document.end
        self._displayed_voice_draft = widget.text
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

    def _sync_manager_queues(self) -> None:
        managers = self.manager_queues()
        selection_changed = self._reconcile_queue_selection(managers)
        structure_changed = self._queue_snapshot is None or managers != self._queue_snapshot
        if structure_changed or selection_changed:
            self._queue_snapshot = managers
            self.render_manager_queues()
        else:
            self._queue_snapshot = managers
        self._sync_session_tail()

    def _reconcile_queue_selection(self, managers: tuple[ManagerQueueView, ...]) -> bool:
        old_entries = self._queue_entries
        old_selection = self._selected_task
        old_worker = self._selected_worker_id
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
        selected = next(
            (
                task
                for project, task in self._queue_entries
                if (project, task.id) == self._selected_task
            ),
            None,
        )
        worker_ids = tuple(worker.id for worker in selected.workers) if selected else ()
        self._selected_worker_id = next(iter(worker_ids), None)
        if self._selected_worker_id != old_worker:
            self._reset_session_tail()
        return self._selected_task != old_selection or self._selected_worker_id != old_worker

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
        selected = self._queue_entries[target][1]
        self._selected_worker_id = selected.workers[0].id if selected.workers else None
        self._reset_session_tail()
        self.render_manager_queues()
        self._sync_session_tail()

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
            if not manager.tasks:
                log.write(Text("  └─ queue empty", style="#5f6b78"))
                continue
            for task in manager.tasks:
                status = task.activity
                state_style = lifecycle_style(status, task.state)
                if (
                    task.state not in {"done", "failed"}
                    and task.workers
                    and task.workers[0].state in {"starting", "idle", "busy"}
                ):
                    worker = task.workers[0]
                    status = f"{worker.state}{' stale' if worker.stale else ''}"
                    state_style = "bold #d08770" if worker.stale else lifecycle_style(worker.state)
                selected = (manager.project, task.id) == self._selected_task
                if selected:
                    selected_line = len(log.lines)
                marker = "▶ " if selected else "  "
                title_style = "bold reverse" if selected and log.has_focus else "bold"
                log.write(
                    Text.assemble(
                        (marker, "bold #88c0d0" if selected else "#4c566a"),
                        ("├─ ", "#4c566a"),
                        (safe_display_text(task.title, single_line=True), title_style),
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
        if selected_line is not None:
            log.scroll_to(y=selected_line, animate=False, force=True)

    def _reset_session_tail(self) -> None:
        if self._session_tail_task is not None:
            self._session_tail_task.cancel()
            self._session_tail_task = None
        self._session_tail_loaded_at = 0.0
        self._session_tail_view = SessionTailView(
            "loading" if self._selected_worker_id and self.session_tail else "unavailable"
        )
        if self.is_mounted:
            self._render_session_tail()

    def _sync_session_tail(self) -> None:
        worker_id = self._selected_worker_id
        if worker_id is None or self.session_tail is None:
            self._session_tail_view = SessionTailView("unavailable")
            self._render_session_tail()
            return
        if self._session_tail_task is not None and not self._session_tail_task.done():
            return
        if monotonic() - self._session_tail_loaded_at < 0.5:
            return
        self._session_tail_task = asyncio.create_task(self._load_session_tail(worker_id))

    async def _load_session_tail(self, worker_id: str) -> None:
        try:
            assert self.session_tail is not None
            view = await asyncio.wait_for(self.session_tail(worker_id), timeout=3)
        except asyncio.CancelledError:
            raise
        except Exception:
            view = SessionTailView("unavailable")
        if worker_id != self._selected_worker_id:
            return
        self._session_tail_view = view
        self._session_tail_loaded_at = monotonic()
        self._render_session_tail()

    def _render_session_tail(self) -> None:
        log = self.query_one("#session-tail", RichLog)
        log.clear()
        selected = next(
            (
                task
                for project, task in self._queue_entries
                if (project, task.id) == self._selected_task
            ),
            None,
        )
        if selected is None:
            log.write(Text("Select a queued task to inspect its worker session.", style="#5f6b78"))
            return
        if self._selected_worker_id is None:
            log.write(Text("No worker session for this task.", style="#5f6b78"))
            return
        state = self._session_tail_view.state
        style = lifecycle_style(state)
        log.write(
            Text.assemble(
                (f"{safe_display_text(selected.title, single_line=True)}  ", "bold"),
                (state, style),
            )
        )
        messages = {
            "loading": "Loading session output...",
            "unavailable": "Session output is unavailable.",
            "empty": "No session output yet.",
            "failed": "Worker session failed.",
        }
        text = self._session_tail_view.text or messages.get(state, "")
        if text:
            log.write(Text(safe_display_text(text), style="#bf616a" if state == "failed" else ""))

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
