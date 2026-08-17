from __future__ import annotations

from dataclasses import dataclass

from textual import events
from textual.message import Message
from textual.reactive import reactive
from textual.widget import Widget
from textual.widgets import Static

from master.core.entities import Answer, CompoundCard, Question


class InboxPanel(Widget):
    """Inbox panel showing compound question cards."""

    DEFAULT_CSS = """
    InboxPanel {
        height: auto;
        max-height: 30vh;
        border-top: solid $primary;
        display: none;
    }
    InboxPanel.has-cards {
        display: block;
    }
    InboxPanel.--focused {
        border-top: solid $primary;
    }
    """

    can_focus = True
    voice_mode: reactive[bool] = reactive(False)

    @dataclass
    class AnswerSubmitted(Message):
        card_id: str
        answers: list[Answer]

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._cards: list[CompoundCard] = []
        self._active_index: int = 0
        self._question_index: int = 0
        # Single-select: {question_index: option_index}
        self._selections: dict[int, int] = {}
        # Multi-select: {question_index: set of option indices}
        self._multi_selections: dict[int, set[int]] = {}
        self._header = Static("", id="inbox-header")
        self._body = Static("", id="inbox-body")

    def compose(self):
        yield self._header
        yield self._body

    def set_cards(self, cards: list[CompoundCard]) -> None:
        self._cards = cards
        if cards:
            self.add_class("has-cards")
            self._active_index = min(self._active_index, len(cards) - 1)
            self._selections = {}
            self._multi_selections = {}
            self._refresh_display()
        else:
            self.remove_class("has-cards")

    def _refresh_display(self) -> None:
        if not self._cards:
            self._header.update("")
            self._body.update("")
            return
        count = len(self._cards)
        self._header.update(f"─ Inbox ({count}) ─")
        card = self._cards[self._active_index]
        self._body.update(self.render_card(card))

    def render_card(self, card: CompoundCard) -> str:
        lines = [f"▶ {card.task_id} ({len(card.questions)} questions)"]
        for i, q in enumerate(card.questions):
            if self.voice_mode:
                rec_idx = q.recommended
                lines.append("")
                lines.append(f"  {i + 1}. {q.text} (rec: {chr(97 + rec_idx)})")
                for j, opt in enumerate(q.options):
                    lines.append(f"     {chr(97 + j)}. {opt}")
            elif q.multi_select:
                selected = self._multi_selections.get(i, set())
                is_focused = (i == self._question_index)
                lines.append(f"  {i + 1}. {q.text}")
                for j, opt in enumerate(q.options):
                    checked = "☑" if j in selected else "☐"
                    pointer = " ▸" if is_focused and j == self._get_option_cursor(i, q) else "  "
                    lines.append(f"    {pointer}{checked} {opt}")
            else:
                sel = self._selections.get(i, q.recommended)
                is_focused = (i == self._question_index)
                lines.append(f"  {i + 1}. {q.text}")
                for j, opt in enumerate(q.options):
                    marker = "●" if j == sel else "○"
                    pointer = " ▸" if is_focused and j == sel else "  "
                    lines.append(f"    {pointer}{marker} {opt}")
        return "\n".join(lines)

    def _get_option_cursor(self, question_idx: int, q: Question) -> int:
        """For multi-select, track which option the cursor is on."""
        return self._selections.get(question_idx, q.recommended)

    @property
    def active_card(self) -> CompoundCard | None:
        if not self._cards:
            return None
        return self._cards[self._active_index]

    def navigate_card(self, delta: int) -> None:
        if not self._cards:
            return
        self._active_index = max(0, min(len(self._cards) - 1, self._active_index + delta))
        self._question_index = 0
        self._selections = {}
        self._multi_selections = {}
        self._refresh_display()

    def navigate_question(self, delta: int) -> None:
        card = self.active_card
        if not card:
            return
        self._question_index = max(
            0, min(len(card.questions) - 1, self._question_index + delta)
        )
        self._refresh_display()

    def select_option(self, delta: int) -> None:
        card = self.active_card
        if not card:
            return
        q = card.questions[self._question_index]
        current = self._selections.get(self._question_index, q.recommended)
        new = max(0, min(len(q.options) - 1, current + delta))
        self._selections[self._question_index] = new
        self._refresh_display()

    def toggle_option(self) -> None:
        """Toggle current option for multi-select, or select for single-select."""
        card = self.active_card
        if not card:
            return
        q = card.questions[self._question_index]
        cursor = self._selections.get(self._question_index, q.recommended)
        if q.multi_select:
            selected = self._multi_selections.setdefault(self._question_index, set())
            if cursor in selected:
                selected.discard(cursor)
            else:
                selected.add(cursor)
        else:
            self._selections[self._question_index] = cursor
        self._refresh_display()

    def submit_answers(self) -> list[Answer]:
        card = self.active_card
        if not card:
            return []
        answers = []
        for i, q in enumerate(card.questions):
            if q.multi_select:
                selected = self._multi_selections.get(i, set())
                answers.append(Answer(
                    question_index=i,
                    selected_options=tuple(sorted(selected)),
                ))
            else:
                sel = self._selections.get(i, q.recommended)
                answers.append(Answer(question_index=i, selected_option=sel))
        self.post_message(self.AnswerSubmitted(card_id=card.id, answers=answers))
        return answers

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "up":
            self.select_option(-1)
            event.stop()
        elif event.key == "down":
            self.select_option(1)
            event.stop()
        elif event.key in ("left", "shift+tab"):
            self.navigate_question(-1)
            event.stop()
        elif event.key in ("right", "tab"):
            self.navigate_question(1)
            event.stop()
        elif event.key == "space":
            self.toggle_option()
            event.stop()
        elif event.key == "enter":
            self.submit_answers()
            event.stop()
        elif event.key == "escape":
            self.app.query_one("#task-input").focus()
            event.stop()
