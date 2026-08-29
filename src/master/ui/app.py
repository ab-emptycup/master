from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from rich.console import RenderableType
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import RichLog, Static

from master.core.entities import CompoundCard
from master.events.types import EventRecord
from master.ui.input_panel import InputPanel
from master.ui.inputs_panel import InputsPanel
from master.ui.stream_panel import StreamPanel


class MasterTUI(App):
    """Master orchestrator TUI — left column (queue + stream + input), right column (inputs)."""

    CSS = """
    Screen {
        background: $background;
    }

    #workspace {
        height: 1fr;
        background: $background;
    }

    #left-pane {
        width: 1fr;
        background: $background;
        border-right: solid $primary-muted;
        padding: 0 1 1 1;
    }

    #queue-pane {
        height: 2fr;
        background: $background;
    }

    #stream-pane {
        height: 3fr;
        background: $background;
    }

    #inputs-pane {
        width: 1fr;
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

    StreamPanel {
        height: 1fr;
        background: $background;
        scrollbar-color: $primary-muted;
        scrollbar-background: $background;
    }

    #task-queues {
        height: 1fr;
        background: $background;
        overflow-x: hidden;
        scrollbar-color: $primary-muted;
        scrollbar-background: $background;
    }
    """

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", priority=True),
        Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
        Binding("ctrl+p", "cycle_queue_project", "Queue project", priority=True),
        Binding("tab", "toggle_inbox_focus", "Inbox", show=False),
    ]

    def __init__(
        self,
        on_input: Callable[[str], Awaitable[None]] | None = None,
        on_answer: Callable[[str, list], Awaitable[None]] | None = None,
        projects: tuple[str, ...] = (),
        on_queue_project: Callable[[str | None], Awaitable[None]] | None = None,
        version: str = "",
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._on_input = on_input
        self._on_answer = on_answer
        self._queue_projects = (None, *projects)
        self._queue_project_index = 0
        self._on_queue_project = on_queue_project
        self._version = version

    def compose(self) -> ComposeResult:
        with Horizontal(id="workspace"):
            with Vertical(id="left-pane"):
                with Vertical(id="queue-pane"):
                    yield Static("QUEUE — All", id="queue-heading", classes="section-heading")
                    yield RichLog(id="task-queues", wrap=False, highlight=False, markup=False)
                with Vertical(id="stream-pane"):
                    yield Static("STREAM", classes="section-heading")
                    yield StreamPanel(id="stream")
                yield InputPanel(
                    id="task-input",
                    placeholder="Give master a task...",
                )
            with Vertical(id="inputs-pane"):
                yield Static("INPUTS", classes="section-heading")
                yield InputsPanel(id="inputs")

    def on_mount(self) -> None:
        if self._version:
            self.query_one("#stream", StreamPanel).append_line(
                Text(f"master {self._version}", style="dim")
            )
        self.query_one("#task-input", InputPanel).focus()

    def on_input_panel_submitted(self, event: InputPanel.Submitted) -> None:
        if event.mode == "task":
            lines = event.text.split("\n")
            echo = "\n  ".join(lines)
            self.query_one("#stream", StreamPanel).append_line(Text(f"▸ {echo}"))
            if self._on_input:
                result = self._on_input(event.text)
                if asyncio.iscoroutine(result):
                    asyncio.create_task(result)

    def on_inputs_panel_answer_submitted(self, event: InputsPanel.AnswerSubmitted) -> None:
        if self._on_answer:
            result = self._on_answer(event.card_id, event.answers)
            if asyncio.iscoroutine(result):
                asyncio.create_task(result)

    def add_event(self, event: EventRecord | None, rendered: RenderableType) -> None:
        if event is None and isinstance(rendered, str):
            rendered = Text(rendered, style="grey50")
        self.query_one("#stream", StreamPanel).append_line(rendered)

    def set_inbox_cards(self, cards: list[CompoundCard]) -> None:
        self.query_one("#inputs", InputsPanel).set_question_cards(cards)

    def update_task_queue(self, text: RenderableType) -> None:
        queue = self.query_one("#task-queues", RichLog)
        queue.clear()
        queue.write(text)

    def action_toggle_inbox_focus(self) -> None:
        inputs = self.query_one("#inputs", InputsPanel)
        if not inputs.has_class("has-cards"):
            return
        if inputs.has_focus:
            # If card has multiple tabs, cycle tabs instead of toggling away
            card = inputs.active_card
            if card and len(card.questions) > 1:
                inputs.navigate_question(1)
                return
            self.query_one("#task-input", InputPanel).focus()
        else:
            inputs.focus()

    def action_cycle_queue_project(self) -> None:
        self._queue_project_index = (
            self._queue_project_index + 1
        ) % len(self._queue_projects)
        project = self._queue_projects[self._queue_project_index]
        label = project or "All"
        self.query_one("#queue-heading", Static).update(f"QUEUE — {label}")
        if self._on_queue_project:
            result = self._on_queue_project(project)
            if asyncio.iscoroutine(result):
                asyncio.create_task(result)

    def clear_stream(self) -> None:
        self.query_one("#stream", StreamPanel).clear()
