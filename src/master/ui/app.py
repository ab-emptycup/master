from __future__ import annotations

from collections.abc import Callable

from textual.app import App, ComposeResult
from textual.binding import Binding

from master.core.entities import Answer, CompoundCard
from master.events.types import EventRecord
from master.ui.inbox_panel import InboxPanel
from master.ui.input_panel import InputPanel
from master.ui.stream_panel import StreamPanel


class MasterTUI(App):
    """Master orchestrator TUI with stream, inbox, and input panels."""

    CSS = """
    Screen {
        layout: vertical;
    }
    """

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("tab", "toggle_mode", "Toggle Mode", show=False),
        Binding("up", "navigate_up", "Up", show=False),
        Binding("down", "navigate_down", "Down", show=False),
        Binding("left", "select_left", "Left", show=False),
        Binding("right", "select_right", "Right", show=False),
        Binding("ctrl+c", "cancel_task", "Cancel", show=False),
    ]

    def __init__(
        self,
        on_input: Callable[[str], None] | None = None,
        on_answer: Callable[[str, list], None] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._on_input = on_input
        self._on_answer = on_answer
        self._closing = False

    def compose(self) -> ComposeResult:
        yield StreamPanel(id="stream")
        yield InboxPanel(id="inbox")
        yield InputPanel(id="input")

    def on_mount(self) -> None:
        self.query_one(InputPanel).focus()

    def on_input_panel_submitted(self, event: InputPanel.Submitted) -> None:
        if event.mode == "task" and self._on_input:
            self._on_input(event.text)

    def on_inbox_panel_answer_submitted(self, event: InboxPanel.AnswerSubmitted) -> None:
        if self._on_answer:
            self._on_answer(event.card_id, event.answers)

    def action_toggle_mode(self) -> None:
        self.query_one(InputPanel).toggle_mode()

    def action_navigate_up(self) -> None:
        inbox = self.query_one(InboxPanel)
        if inbox.has_class("has-cards"):
            inbox.navigate_question(-1)

    def action_navigate_down(self) -> None:
        inbox = self.query_one(InboxPanel)
        if inbox.has_class("has-cards"):
            inbox.navigate_question(1)

    def action_select_left(self) -> None:
        inbox = self.query_one(InboxPanel)
        if inbox.has_class("has-cards"):
            inbox.select_option(-1)

    def action_select_right(self) -> None:
        inbox = self.query_one(InboxPanel)
        if inbox.has_class("has-cards"):
            inbox.select_option(1)

    def action_cancel_task(self) -> None:
        pass

    def action_quit(self) -> None:
        self._closing = True
        self.exit()

    def add_event(self, event: EventRecord, rendered: str) -> None:
        self.query_one(StreamPanel).append_line(rendered)

    def set_inbox_cards(self, cards: list[CompoundCard]) -> None:
        self.query_one(InboxPanel).set_cards(cards)
