from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass

from textual import events
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Static

from master.core.entities import Answer, CompoundCard, Question

CONTEXT_WRAP_WIDTH = 60
DIVIDER = "───"
# Visible column where note text starts: "  " + "▸ "/"  " + "notes: "
NOTES_INDENT = 11


def _md_to_rich(line: str) -> str:
    """Convert common markdown to Rich markup."""
    # Headers → bold
    m = re.match(r"^(#{1,3})\s+(.+)$", line)
    if m:
        return f"[bold]{m.group(2)}[/bold]"
    # Bold **text** or __text__
    line = re.sub(r"\*\*(.+?)\*\*", r"[bold]\1[/bold]", line)
    line = re.sub(r"__(.+?)__", r"[bold]\1[/bold]", line)
    # Italic *text* or _text_ (but not inside paths/identifiers)
    line = re.sub(r"(?<!\w)\*([^*]+?)\*(?!\w)", r"[italic]\1[/italic]", line)
    # Inline code `text`
    line = re.sub(r"`([^`]+?)`", r"[bold cyan]\1[/bold cyan]", line)
    # Bullets: - or * at start
    m = re.match(r"^(\s*)[*-]\s+(.+)$", line)
    if m:
        return f"{m.group(1)}• {m.group(2)}"
    return line


class InputsPanel(Widget):
    """Right-column panel showing stacked compound question cards."""

    DEFAULT_CSS = """
    InputsPanel {
        height: auto;
        max-height: 100%;
        display: none;
        dock: bottom;
    }
    InputsPanel.has-cards {
        display: block;
    }
    #inputs-collapsed {
        height: auto;
        color: $text-muted;
    }
    #inputs-active {
        height: auto;
        max-height: 100%;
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
        # Single-select: {question_index: option_index}
        self._selections: dict[int, int] = {}
        # Multi-select: {question_index: set of option indices}
        self._multi_selections: dict[int, set[int]] = {}
        self._notes: dict[int, str] = {}
        self._other_text: dict[int, str] = {}
        self._submit_armed = False
        self._editing_notes = False
        # Per-card draft storage: card_id → (tab, selections, multi, notes, other)
        self._drafts: dict[str, tuple[int, dict, dict, dict, dict]] = {}
        self._collapsed = Static("", id="inputs-collapsed")
        self._active = Static("", id="inputs-active")

    def compose(self):
        yield self._collapsed
        yield self._active

    def _save_draft(self) -> None:
        """Snapshot current editing state for the active card."""
        card = self.active_card
        if not card:
            return
        self._drafts[card.id] = (
            self._active_tab,
            dict(self._selections),
            {k: set(v) for k, v in self._multi_selections.items()},
            dict(self._notes),
            dict(self._other_text),
        )

    def _load_draft(self, card_id: str) -> None:
        """Restore editing state for a card, or reset to defaults."""
        if card_id in self._drafts:
            tab, sel, multi, notes, other = self._drafts[card_id]
            self._active_tab = tab
            self._selections = sel
            self._multi_selections = multi
            self._notes = notes
            self._other_text = other
        else:
            self._active_tab = 0
            self._selections = {}
            self._multi_selections = {}
            self._notes = {}
            self._other_text = {}

    def set_question_cards(self, cards: list[CompoundCard]) -> None:
        # Save draft for the card currently being edited
        self._save_draft()

        prev_id = self.active_card.id if self.active_card else None
        had_cards = bool(self._cards)
        self._cards = list(cards)

        if self._cards:
            self.add_class("has-cards")
            # Purge drafts for cards no longer in the list
            live_ids = {c.id for c in self._cards}
            self._drafts = {k: v for k, v in self._drafts.items() if k in live_ids}

            # Stay on the same card if it's still present
            kept = next(
                (i for i, c in enumerate(self._cards) if c.id == prev_id),
                None,
            )
            if kept is not None:
                self._active_index = kept
            else:
                self._active_index = len(self._cards) - 1
                self._submit_armed = False
                self._editing_notes = False

            self._load_draft(self._cards[self._active_index].id)

            if not had_cards:
                try:
                    self.focus()
                except Exception:
                    pass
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
        self._save_draft()
        self._active_index = max(0, min(len(self._cards) - 1, self._active_index + delta))
        self._load_draft(self._cards[self._active_index].id)
        self._submit_armed = False
        self._editing_notes = False
        self._refresh_display()

    def navigate_question(self, delta: int) -> None:
        """Switch the active tab (one tab per question)."""
        card = self.active_card
        if not card:
            return
        total = len(card.questions)
        self._active_tab = max(0, min(total - 1, self._active_tab + delta))
        self._refresh_display()

    def select_option(self, delta: int) -> None:
        card = self.active_card
        if not card:
            return
        if self._editing_notes:
            return
        qi = self._active_tab
        q = card.questions[qi]
        current = self._selections.get(qi, q.recommended)
        new = max(0, min(len(q.options) - 1, current + delta))
        self._selections[qi] = new
        self._refresh_display()

    def toggle_option(self) -> None:
        card = self.active_card
        if not card:
            return
        qi = self._active_tab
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
                if i in self._selections:
                    cursor = self._selections[i]
                    sel = cursor if 0 <= cursor < len(q.options) else None
                elif q.recommended >= 0:
                    sel = q.recommended
                else:
                    sel = None
                answers.append(Answer(question_index=i, selected_option=sel, clarification=notes))
        return answers

    def submit_answers(self) -> list[Answer]:
        card = self.active_card
        if not card:
            return []
        answers = self.get_answers()
        self.post_message(self.AnswerSubmitted(card_id=card.id, answers=answers))
        return answers

    def _tab_label(self, q: Question) -> str:
        if q.label:
            return q.label
        # Fallback: first 2 words
        words = q.text.rstrip(":?").strip().split()
        return " ".join(words[:2])

    def _question_heading(self, q: Question) -> str:
        if ":" in q.text:
            prefix, _, rest = q.text.partition(":")
            if prefix.strip() and " " not in prefix.strip():
                return rest.strip()
        return q.text

    def _render_tab_bar(self, card: CompoundCard) -> str:
        segments: list[str] = []
        for qi, q in enumerate(card.questions):
            label = self._tab_label(q)
            answered = qi in self._selections or qi in self._multi_selections
            marker = "●" if answered else "○"
            text = f"{marker} {label}"
            if qi == self._active_tab:
                text = f"[bold]{text}[/bold]"
            segments.append(text)
        return " " + "  ".join(segments)

    def _render_context_lines(self, card: CompoundCard) -> list[str]:
        if not card.context:
            return []
        raw = [ln.strip() for ln in card.context.split("\n") if ln.strip()]
        if not raw:
            return []
        if len(raw) == 1:
            wrapped = textwrap.wrap(raw[0], width=CONTEXT_WRAP_WIDTH) or [""]
            return [f"[dim]{line}[/dim]" for line in wrapped]
        heading, *bullets = raw
        lines = [f"[bold]{heading}[/bold]"]
        for bullet in bullets:
            text = bullet if bullet.startswith("•") else f"• {bullet}"
            lines.append(f"[dim]{text}[/dim]")
        return lines

    def _render_question_lines(self, card: CompoundCard, qi: int) -> list[str]:
        q = card.questions[qi]
        cursor = self._selections.get(qi, q.recommended)
        selected_multi = self._multi_selections.get(qi, set())
        heading = self._question_heading(q)
        lines = [f"[bold]{heading}[/bold]"] if heading else []

        if not q.options and q.descriptions:
            # Display-only section: wrap bullets to panel width
            pw = self._panel_width()
            # 2-char left indent on all lines
            wrap_width = max(pw - 2, 40) if pw > 0 else 120
            for desc in q.descriptions:
                for dl in desc.split("\n"):
                    stripped = dl.lstrip()
                    is_bullet = stripped.startswith(("- ", "* ", "• "))
                    if is_bullet:
                        leading = len(dl) - len(stripped)
                        prefix = " " * leading
                        cont_indent = prefix + "  "
                        first_width = wrap_width - len(prefix) - 2
                        rest_width = wrap_width - len(cont_indent)
                        wrapped = textwrap.wrap(
                            stripped[2:],
                            width=max(first_width, 20),
                            subsequent_indent="",
                        )
                        if wrapped:
                            lines.append(f"  {prefix}{_md_to_rich('• ' + wrapped[0])}")
                            # Re-wrap remaining text at continuation width
                            leftover = " ".join(wrapped[1:])
                            if leftover:
                                for wl in textwrap.wrap(leftover, width=max(rest_width, 20)):
                                    lines.append(f"  {cont_indent}{_md_to_rich(wl)}")
                        else:
                            lines.append(f"  {_md_to_rich(dl)}")
                    else:
                        lines.append(f"  {_md_to_rich(dl)}")
        else:
            for j, opt in enumerate(q.options):
                is_recommended = j == q.recommended
                if q.multi_select:
                    marker = "☑" if j in selected_multi else "☐"
                else:
                    marker = "●" if j == cursor else "○"
                pointer = "▸ " if j == cursor else "  "
                rec_mark = " [bold](rec)[/bold]" if is_recommended else ""
                line = f"  {pointer}{marker} {opt}{rec_mark}"
                if opt.lower() == "other" and j == cursor:
                    typed = self._other_text.get(qi, "")
                    line += f" [italic]{typed}▏[/italic]"
                lines.append(line)
                if q.descriptions and j < len(q.descriptions) and q.descriptions[j]:
                    lines.append(f"      [dim]{q.descriptions[j]}[/dim]")

        lines.append("")
        lines.extend(self._render_notes_lines(qi))
        return lines

    def _panel_width(self) -> int:
        pw = self.size.width
        if pw <= 0:
            pw = self._active.size.width if self._active.size.width > 0 else 0
        return pw

    def _render_notes_lines(self, qi: int) -> list[str]:
        """Notes row with a hanging indent: wrapped text aligns under the label."""
        notes_text = self._notes.get(qi, "")
        editing = self._editing_notes
        label = "  ▸ notes: " if editing else "  [dim]  notes: "
        if not notes_text:
            return [f"{label}▏"] if editing else ["  [dim]  notes:[/dim]"]

        pw = self._panel_width()
        wrap_width = max(pw - NOTES_INDENT, 20) if pw > 0 else 120 - NOTES_INDENT
        visual: list[str] = []
        for logical in notes_text.split("\n"):
            # `or [""]` keeps blank lines, which textwrap.wrap drops
            visual.extend(textwrap.wrap(logical, width=wrap_width) or [""])

        cont = " " * NOTES_INDENT
        out = [f"{label}{visual[0]}"]
        for text in visual[1:]:
            out.append(f"{cont}{text}" if editing else f"  [dim]{cont[2:]}{text}[/dim]")
        if editing:
            # textwrap drops trailing spaces; keep them so the cursor tracks typing
            out[-1] += notes_text[len(notes_text.rstrip(" ")):] + "▏"
        else:
            out[0] += "[/dim]"
        return out

    def render_active_card(self) -> str:
        card = self.active_card
        if not card:
            return ""
        lines: list[str] = []
        context_lines = self._render_context_lines(card)
        if context_lines:
            lines.extend(context_lines)
            lines.append("")
        lines.append(self._render_tab_bar(card))
        lines.append(DIVIDER)
        lines.append("")
        lines.extend(self._render_question_lines(card, self._active_tab))
        if self._submit_armed:
            lines.append("")
            lines.append("[bold reverse] ⏎ Enter to submit [/bold reverse]")
        return "\n".join(lines)

    def _render_collapsed(self) -> str:
        if len(self._cards) <= 1:
            return ""
        return "\n".join(
            f"▪ {card.task_id} ({len(card.questions)} questions)"
            for i, card in enumerate(self._cards)
            if i != self._active_index
        )

    def on_resize(self, event) -> None:
        self._refresh_display()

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
        qi = self._active_tab
        q = card.questions[qi]
        cursor = self._selections.get(qi, q.recommended)
        typing_other = (
            q.options and 0 <= cursor < len(q.options)
            and q.options[cursor].lower() == "other"
        )
        typing_notes = self._editing_notes

        if event.key != "enter" and self._submit_armed:
            self._submit_armed = False
            self._refresh_display()

        if event.key == "shift+up":
            self.navigate_card(-1)
            event.stop()
        elif event.key == "shift+down":
            self.navigate_card(1)
            event.stop()
        elif event.key in ("up", "escape") and typing_notes:
            self._editing_notes = False
            self._refresh_display()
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
        elif event.key == "shift+enter" and typing_notes:
            self._notes[qi] = self._notes.get(qi, "") + "\n"
            self._refresh_display()
            event.stop()
        elif event.key == "enter":
            if self._submit_armed:
                self._submit_armed = False
                self.submit_answers()
            else:
                self._submit_armed = True
                self._refresh_display()
            event.stop()
        elif event.key == "n" and not typing_other and not typing_notes:
            self._editing_notes = True
            self._refresh_display()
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
