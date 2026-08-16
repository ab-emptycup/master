from __future__ import annotations

from dataclasses import dataclass

from textual.message import Message
from textual.reactive import reactive
from textual.widgets import TextArea


class InputPanel(TextArea):
    """Input area with mode switching between task input and inbox answers."""

    DEFAULT_CSS = """
    InputPanel {
        height: auto;
        min-height: 3;
        max-height: 10;
        border-top: solid $primary;
    }
    """

    mode: reactive[str] = reactive("task")

    @dataclass
    class Submitted(Message):
        text: str
        mode: str

    def __init__(self, **kwargs) -> None:
        super().__init__(language=None, **kwargs)

    def toggle_mode(self) -> str:
        self.mode = "inbox" if self.mode == "task" else "task"
        return self.mode

    def set_text(self, text: str) -> None:
        self.clear()
        self.insert(text)

    def action_submit(self) -> None:
        text = self.text.strip()
        if text:
            self.post_message(self.Submitted(text=text, mode=self.mode))
            self.clear()
