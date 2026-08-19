from __future__ import annotations

import textwrap
from dataclasses import dataclass

from textual import events
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Static

from master.core.entities import Answer, CompoundCard, Question

CONTEXT_WRAP_WIDTH = 60
TAB_LABEL_WIDTH = 15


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
        self._active_tab: int = 0
        self._context_read: bool = False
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
            self._active_tab = 0
            self._context_read = False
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
        self._active_tab = 0
        self._context_read = False
        self._refresh_display()

    def _tab_count(self, card: CompoundCard) -> int:
        return len(card.questions) + (1 if card.context else 0)

    def _is_context_tab(self, card: CompoundCard, tab: int) -> bool:
        return bool(card.context) and tab == 0

    def _question_index_for_tab(self, card: CompoundCard, tab: int) -> int:
        return tab - 1 if card.context else tab

    def navigate_question(self, delta: int) -> None:
        """Switch the active tab (context tab, or one tab per question)."""
        card = self.active_card
        if not card:
            return
        total = self._tab_count(card)
        self._active_tab = max(0, min(total - 1, self._active_tab + delta))
        self._refresh_display()

    def _num_rows(self, q: Question) -> int:
        # options + trailing notes row
        return len(q.options) + 1

    def select_option(self, delta: int) -> None:
        card = self.active_card
        if not card or self._is_context_tab(card, self._active_tab):
            return
        qi = self._question_index_for_tab(card, self._active_tab)
        q = card.questions[qi]
        current = self._selections.get(qi, q.recommended)
        max_row = self._num_rows(q) - 1
        new = max(0, min(max_row, current + delta))
        self._selections[qi] = new
        self._refresh_display()

    def toggle_option(self) -> None:
        card = self.active_card
        if not card or self._is_context_tab(card, self._active_tab):
            return
        qi = self._question_index_for_tab(card, self._active_tab)
        q = card.questions[qi]
        cursor = self._selections.get(qi, q.recommended)
        if cursor >= len(q.options):
            return
        if q.multi_select:
            selected = self._multi_selections.setdefault(qi, set())
            if cursor in selected:
                selected.discard(cursor)
            else:
                selected.add(cursor)
        else:
            self._selections[qi] = cursor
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

    def _render_tab_bar(self, card: CompoundCard) -> str:
        total = self._tab_count(card)
        segments: list[str] = []
        for t in range(total):
            if self._is_context_tab(card, t):
                label = "Context"
                answered = self._context_read
            else:
                qi = self._question_index_for_tab(card, t)
                q = card.questions[qi]
                label = q.text[:TAB_LABEL_WIDTH]
                answered = qi in self._selections or qi in self._multi_selections
            marker = "●" if answered else "○"
            bracket = f"[{marker} {label}]"
            segments.append(f"▸{bracket}" if t == self._active_tab else bracket)
        return " " + " ".join(segments)

    def _render_context_lines(self, card: CompoundCard) -> list[str]:
        if not card.context:
            return []
        wrapped = textwrap.wrap(card.context, width=CONTEXT_WRAP_WIDTH) or [""]
        return [f"[dim]{line}[/dim]" for line in wrapped]

    def _render_question_lines(self, card: CompoundCard, qi: int) -> list[str]:
        q = card.questions[qi]
        cursor = self._selections.get(qi, q.recommended)
        selected_multi = self._multi_selections.get(qi, set())
        lines = [f"[bold]{q.text}[/bold]"]
        for j, opt in enumerate(q.options):
            is_recommended = j == q.recommended
            if q.multi_select:
                marker = "☑" if j in selected_multi else "☐"
            else:
                marker = "●" if j == cursor else "○"
            pointer = "▸ " if j == cursor else "  "
            line = f"  {pointer}{marker} {opt}"
            if is_recommended:
                line += " [bold](rec)[/bold]"
            if q.descriptions and j < len(q.descriptions) and q.descriptions[j]:
                line += f" [dim]— {q.descriptions[j]}[/dim]"
            if opt.lower() == "other" and j == cursor:
                typed = self._other_text.get(qi, "")
                line += f" [italic]{typed}▏[/italic]"
            lines.append(line)
        notes_pointer = "▸ " if cursor == len(q.options) else "  "
        notes_text = self._notes.get(qi, "")
        lines.append(f"  {notes_pointer}[dim]notes: {notes_text}[/dim]")
        return lines

    def render_active_card(self) -> str:
        card = self.active_card
        if not card:
            return ""
        tab_bar = self._render_tab_bar(card)
        divider = "━" * len(tab_bar)
        lines = [tab_bar, divider, ""]
        if self._is_context_tab(card, self._active_tab):
            lines.extend(self._render_context_lines(card))
        else:
            qi = self._question_index_for_tab(card, self._active_tab)
            lines.extend(self._render_question_lines(card, qi))
        return "\n".join(lines)

    def _render_collapsed(self) -> str:
        if len(self._cards) <= 1:
            return ""
        return "\n".join(
            f"▪ {card.task_id} ({len(card.questions)} questions)"
            for i, card in enumerate(self._cards)
            if i != self._active_index
        )

    def _refresh_display(self) -> None:
        if not self._cards:
            self._collapsed.update("")
            self._active.update("")
            return
        card = self.active_card
        if card and self._is_context_tab(card, self._active_tab):
            self._context_read = True
        self._collapsed.update(self._render_collapsed())
        self._active.update(self.render_active_card())

    async def _on_key(self, event: events.Key) -> None:
        card = self.active_card
        if not card:
            return
        is_context = self._is_context_tab(card, self._active_tab)
        qi: int | None = None
        typing_other = False
        typing_notes = False
        if not is_context:
            qi = self._question_index_for_tab(card, self._active_tab)
            q = card.questions[qi]
            cursor = self._selections.get(qi, q.recommended)
            typing_other = (
                cursor < len(q.options)
                and q.options[cursor].lower() == "other"
            )
            typing_notes = cursor == len(q.options)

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
                self._notes[qi] = self._notes.get(qi, "")[:-1]
            else:
                self._other_text[qi] = self._other_text.get(qi, "")[:-1]
            self._refresh_display()
            event.stop()
        elif (typing_other or typing_notes) and event.character and event.character.isprintable():
            if typing_notes:
                self._notes[qi] = self._notes.get(qi, "") + event.character
            else:
                self._other_text[qi] = self._other_text.get(qi, "") + event.character
            self._refresh_display()
            event.stop()
