from __future__ import annotations

from dataclasses import dataclass

from textual import events
from textual.message import Message
from textual.reactive import reactive
from textual.widgets import TextArea


class InputPanel(TextArea):
    """Input area with enter-to-submit and mode switching."""

    DEFAULT_CSS = """
    InputPanel {
        height: auto;
        min-height: 2;
        max-height: 10;
        border: none;
        border-top: solid $primary-muted;
        padding: 0 1;
        background: $background;
    }
    InputPanel:focus {
        border: none;
        border-top: solid $primary;
    }
    """

    mode: reactive[str] = reactive("task")

    @dataclass
    class Submitted(Message):
        text: str
        mode: str

    def __init__(self, **kwargs) -> None:
        super().__init__(
            language=None,
            soft_wrap=True,
            show_line_numbers=False,
            **kwargs,
        )

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "tab":
            event.stop()
            event.prevent_default()
            self.app.action_toggle_inbox_focus()
            return
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            text = self.text.strip()
            if text:
                self.post_message(self.Submitted(text=text, mode=self.mode))
                self.clear()
            return
        if event.key == "shift+enter":
            event.stop()
            event.prevent_default()
            self.replace("\n", *self.selection, maintain_selection_offset=False)
            return
        await super()._on_key(event)

    def toggle_mode(self) -> str:
        self.mode = "inbox" if self.mode == "task" else "task"
        return self.mode

    def action_submit(self) -> None:
        text = self.text.strip()
        if text:
            self.post_message(self.Submitted(text=text, mode=self.mode))
            self.clear()

    def set_text(self, text: str) -> None:
        self.clear()
        self.insert(text)
