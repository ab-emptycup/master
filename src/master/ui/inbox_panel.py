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
        self._selections: dict[int, int] = {}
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
            else:
                opts = []
                for j, opt in enumerate(q.options):
                    sel = self._selections.get(i, q.recommended)
                    if j == sel:
                        opts.append(f"[{opt}]")
                    else:
                        opts.append(opt)
                lines.append(f"  {i + 1}. {q.text}  ► {' '.join(opts)}")
        return "\n".join(lines)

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

    def submit_answers(self) -> list[Answer]:
        card = self.active_card
        if not card:
            return []
        answers = []
        for i, q in enumerate(card.questions):
            sel = self._selections.get(i, q.recommended)
            answers.append(Answer(question_index=i, selected_option=sel))
        self.post_message(self.AnswerSubmitted(card_id=card.id, answers=answers))
        return answers

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "up":
            self.navigate_question(-1)
            event.stop()
        elif event.key == "down":
            self.navigate_question(1)
            event.stop()
        elif event.key in ("left", "shift+tab"):
            self.select_option(-1)
            event.stop()
        elif event.key in ("right", "tab"):
            self.select_option(1)
            event.stop()
        elif event.key == "enter":
            self.submit_answers()
            event.stop()
        elif event.key == "escape":
            self.app.query_one("#task-input").focus()
            event.stop()
