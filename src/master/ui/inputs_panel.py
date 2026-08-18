from __future__ import annotations

from dataclasses import dataclass

from textual import events
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Static

from master.core.entities import Answer, CompoundCard, Question

# Sentinel option index for the trailing notes row.
NOTES_ROW = -1


class InputsPanel(Widget):
    """Right-column panel showing stacked compound question cards."""

    DEFAULT_CSS = """
    InputsPanel {
        height: 1fr;
        display: none;
    }
    InputsPanel.has-cards {
        display: block;
    }
    #inputs-collapsed {
        height: auto;
        color: $text-muted;
    }
    #inputs-active {
        height: 1fr;
    }
    """

    can_focus = True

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
        self._notes: dict[int, str] = {}
        self._other_text: dict[int, str] = {}
        self._collapsed = Static("", id="inputs-collapsed")
        self._active = Static("", id="inputs-active")

    def compose(self):
        yield self._collapsed
        yield self._active

    def set_question_cards(self, cards: list[CompoundCard]) -> None:
        self._cards = list(cards)
        if self._cards:
            self.add_class("has-cards")
            self._active_index = len(self._cards) - 1
            self._question_index = 0
            self._selections = {}
            self._multi_selections = {}
            self._notes = {}
            self._other_text = {}
            self._refresh_display()
        else:
            self.remove_class("has-cards")
            self._collapsed.update("")
            self._active.update("")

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
        self._refresh_display()

    def navigate_question(self, delta: int) -> None:
        card = self.active_card
        if not card:
            return
        self._question_index = max(
            0, min(len(card.questions) - 1, self._question_index + delta)
        )
        self._refresh_display()

    def _num_rows(self, q: Question) -> int:
        # options + trailing notes row
        return len(q.options) + 1

    def select_option(self, delta: int) -> None:
        card = self.active_card
        if not card:
            return
        q = card.questions[self._question_index]
        current = self._selections.get(self._question_index, q.recommended)
        max_row = self._num_rows(q) - 1
        new = max(0, min(max_row, current + delta))
        self._selections[self._question_index] = new
        self._refresh_display()

    def toggle_option(self) -> None:
        card = self.active_card
        if not card:
            return
        q = card.questions[self._question_index]
        cursor = self._selections.get(self._question_index, q.recommended)
        if cursor == NOTES_ROW or cursor >= len(q.options):
            return
        if q.multi_select:
            selected = self._multi_selections.setdefault(self._question_index, set())
            if cursor in selected:
                selected.discard(cursor)
            else:
                selected.add(cursor)
        else:
            self._selections[self._question_index] = cursor
        self._refresh_display()

    def get_answers(self) -> list[Answer]:
        card = self.active_card
        if not card:
            return []
        answers = []
        for i, q in enumerate(card.questions):
            notes = self._notes.get(i, "")
            if q.multi_select:
                selected = self._multi_selections.get(i, set())
                answers.append(Answer(
                    question_index=i,
                    selected_options=tuple(sorted(selected)),
                    clarification=notes,
                ))
            else:
                cursor = self._selections.get(i, q.recommended)
                sel = cursor if 0 <= cursor < len(q.options) else q.recommended
                answers.append(Answer(question_index=i, selected_option=sel, clarification=notes))
        return answers

    def submit_answers(self) -> list[Answer]:
        card = self.active_card
        if not card:
            return []
        answers = self.get_answers()
        self.post_message(self.AnswerSubmitted(card_id=card.id, answers=answers))
        return answers

    def render_active_card(self) -> str:
        card = self.active_card
        if not card:
            return ""
        lines: list[str] = []
        if card.context:
            lines.append(f"[dim]{card.context}[/dim]")
            lines.append("")
        for i, q in enumerate(card.questions):
            is_focused = i == self._question_index
            cursor = self._selections.get(i, q.recommended)
            selected_multi = self._multi_selections.get(i, set())
            lines.append(f"[bold]{i + 1}. {q.text}[/bold]")
            for j, opt in enumerate(q.options):
                is_recommended = j == q.recommended
                if q.multi_select:
                    marker = "☑" if j in selected_multi else "☐"
                else:
                    marker = "●" if j == cursor else "○"
                pointer = "▸ " if is_focused and j == cursor else "  "
                line = f"  {pointer}{marker} {opt}"
                if is_recommended:
                    line += " [bold](rec)[/bold]"
                if q.descriptions and j < len(q.descriptions) and q.descriptions[j]:
                    line += f" [dim]— {q.descriptions[j]}[/dim]"
                if opt.lower() == "other" and j == cursor and is_focused:
                    typed = self._other_text.get(i, "")
                    line += f" [italic]{typed}▏[/italic]"
                lines.append(line)
            notes_pointer = "▸ " if is_focused and cursor == NOTES_ROW else "  "
            notes_text = self._notes.get(i, "")
            lines.append(f"  {notes_pointer}[dim]notes: {notes_text}[/dim]")
        return "\n".join(lines)

    def _render_collapsed(self) -> str:
        if len(self._cards) <= 1:
            return ""
        return "\n".join(
            f"▪ {card.task_id} ({len(card.questions)} questions)"
            for card in self._cards[:-1]
        )

    def _refresh_display(self) -> None:
        if not self._cards:
            self._collapsed.update("")
            self._active.update("")
            return
        self._collapsed.update(self._render_collapsed())
        self._active.update(self.render_active_card())

    async def _on_key(self, event: events.Key) -> None:
        card = self.active_card
        if not card:
            return
        q = card.questions[self._question_index]
        cursor = self._selections.get(self._question_index, q.recommended)
        typing_other = (
            cursor < len(q.options)
            and q.options[cursor].lower() == "other"
        )
        typing_notes = cursor == NOTES_ROW

        if event.key == "shift+up":
            self.navigate_card(-1)
            event.stop()
        elif event.key == "shift+down":
            self.navigate_card(1)
            event.stop()
        elif event.key == "up":
            self.select_option(-1)
            event.stop()
        elif event.key == "down":
            self.select_option(1)
            event.stop()
        elif event.key in ("left", "shift+tab") and not typing_other and not typing_notes:
            self.navigate_question(-1)
            event.stop()
        elif event.key in ("right", "tab") and not typing_other and not typing_notes:
            self.navigate_question(1)
            event.stop()
        elif event.key == "space" and not typing_other and not typing_notes:
            self.toggle_option()
            event.stop()
        elif event.key == "enter":
            self.submit_answers()
            event.stop()
        elif event.key == "escape":
            self.app.query_one("#task-input").focus()
            event.stop()
        elif event.key == "backspace" and (typing_other or typing_notes):
            if typing_notes:
                self._notes[self._question_index] = self._notes.get(
                    self._question_index, ""
                )[:-1]
            else:
                self._other_text[self._question_index] = self._other_text.get(
                    self._question_index, ""
                )[:-1]
            self._refresh_display()
            event.stop()
        elif (typing_other or typing_notes) and event.character and event.character.isprintable():
            if typing_notes:
                self._notes[self._question_index] = (
                    self._notes.get(self._question_index, "") + event.character
                )
            else:
                self._other_text[self._question_index] = (
                    self._other_text.get(self._question_index, "") + event.character
                )
            self._refresh_display()
            event.stop()
