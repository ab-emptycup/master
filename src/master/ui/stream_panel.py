from __future__ import annotations

from rich.console import RenderableType
from rich.text import Text
from textual.widgets import RichLog


class StreamPanel(RichLog):
    """Scrolling stream of rendered events. Auto-scrolls to bottom."""

    DEFAULT_CSS = """
    StreamPanel {
        height: 1fr;
        border-top: solid $primary;
        overflow-x: hidden;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(highlight=False, markup=False, wrap=True, min_width=0, **kwargs)

    def append_line(self, content: RenderableType) -> None:
        if isinstance(content, str):
            content = Text.from_ansi(content)
        self.write(content)
