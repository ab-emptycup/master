from __future__ import annotations

import re

from master.core.entities import CompoundCard, Question


def _make_question_card(card_id: str = "c1", task_id: str = "t1") -> CompoundCard:
    return CompoundCard(
        id=card_id, task_id=task_id,
        questions=(
            Question(
                text="Cache strategy?",
                options=("LRU", "Write-through", "Other"),
                descriptions=("Fast reads, stale risk", "Consistent writes", ""),
                recommended=0,
            ),
        ),
        context="Research found 3 cache patterns in the codebase.",
        source_type="brainstorm",
        session_id="bs-1",
    )



def test_inputs_panel_imports() -> None:
    from master.ui.inputs_panel import InputsPanel
    assert InputsPanel is not None


def test_inputs_panel_set_cards_shows_widget() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card = _make_question_card()
    panel.set_question_cards([card])
    assert panel.has_class("has-cards")


def test_inputs_panel_empty_hides() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([])
    assert not panel.has_class("has-cards")


def test_inputs_panel_active_card_is_last() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card1 = _make_question_card("c1", "t1")
    card2 = _make_question_card("c2", "t2")
    panel.set_question_cards([card1, card2])
    assert panel.active_card is not None
    assert panel.active_card.id == "c2"


def test_inputs_panel_navigate_card_changes_active() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card1 = _make_question_card("c1", "t1")
    card2 = _make_question_card("c2", "t2")
    panel.set_question_cards([card1, card2])
    panel.navigate_card(-1)
    assert panel.active_card.id == "c1"


def test_inputs_panel_select_option() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([_make_question_card()])
    panel.select_option(1)  # move to second option
    answers = panel.get_answers()
    assert answers[0].selected_option == 1


def test_inputs_panel_toggle_multiselect() -> None:
    from master.ui.inputs_panel import InputsPanel
    multi_card = CompoundCard(
        id="mc1", task_id="t1",
        questions=(
            Question(
                text="Select features",
                options=("Auth", "Cache", "Logging"),
                descriptions=("", "", ""),
                recommended=0,
                multi_select=True,
            ),
        ),
    )
    panel = InputsPanel()
    panel.set_question_cards([multi_card])
    panel.toggle_option()  # toggle first option
    panel.select_option(1)  # move to second
    panel.toggle_option()  # toggle second
    answers = panel.get_answers()
    assert set(answers[0].selected_options) == {0, 1}


def test_inputs_panel_render_includes_descriptions() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([_make_question_card()])
    rendered = panel.render_active_card()
    assert "Fast reads, stale risk" in rendered
    assert "Consistent writes" in rendered


def test_inputs_panel_render_includes_context() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([_make_question_card()])
    rendered = panel.render_active_card()
    assert "Research found 3 cache patterns" in rendered


def test_inputs_panel_render_highlights_recommended() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([_make_question_card()])
    rendered = panel.render_active_card()
    assert "(rec)" in rendered or "recommended" in rendered.lower()


def test_inputs_panel_collapsed_after_navigate() -> None:
    """After navigate_card, collapsed area shows non-active cards only."""
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card1 = _make_question_card("c1", "t1")
    card2 = _make_question_card("c2", "t2")
    panel.set_question_cards([card1, card2])
    panel.navigate_card(-1)  # active is now c1
    assert panel.active_card.id == "c1"
    # The collapsed area should show c2, not c1
    collapsed = panel._render_collapsed()
    assert "c2" in collapsed or "t2" in collapsed
    assert "c1" not in collapsed and "t1" not in collapsed


def test_tab_bar_shows_question_labels() -> None:
    """Tab bar includes single-word labels extracted from question text."""
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(
            Question(
                text="Strategy: Cache strategy?",
                options=("LRU", "Write-through"), recommended=0,
            ),
            Question(
                text="Location: Cache location?",
                options=("Service", "Repo"), recommended=0,
            ),
        ),
    )
    panel.set_question_cards([card])
    rendered = panel.render_active_card()
    tab_bar_line = rendered.split("\n")[0]
    assert "Strategy" in tab_bar_line
    assert "Location" in tab_bar_line


def test_tab_only_shows_active_question_options() -> None:
    """Only the active tab's question options are rendered."""
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(
            Question(text="Cache strategy?", options=("LRU", "Write-through"), recommended=0),
            Question(text="Cache location?", options=("Service", "Repo"), recommended=0),
        ),
    )
    panel.set_question_cards([card])
    rendered = panel.render_active_card()
    # Active tab 0 = first question — its options visible
    assert "LRU" in rendered
    # Second question's options NOT visible
    assert "Service" not in rendered


def test_context_renders_when_present() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(Question(text="Q?", options=("A", "B"), recommended=0),),
        context="Research found patterns.",
    )
    panel.set_question_cards([card])
    rendered = panel.render_active_card()
    assert "Research found patterns" in rendered


def test_no_context_tab_when_empty() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(Question(text="Q?", options=("A", "B"), recommended=0),),
    )
    panel.set_question_cards([card])
    rendered = panel.render_active_card()
    assert "Context" not in rendered


def test_navigate_question_switches_tab() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(
            Question(text="Q1?", options=("A",), recommended=0),
            Question(text="Q2?", options=("B",), recommended=0),
        ),
    )
    panel.set_question_cards([card])
    panel.navigate_question(1)  # move to Q2
    rendered = panel.render_active_card()
    assert "B" in rendered
    assert "A" not in rendered  # Q1 options hidden


def test_context_wraps_at_60_chars() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    long_context = "A" * 120  # will need wrapping
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(Question(text="Q?", options=("A",), recommended=0),),
        context=long_context,
    )
    panel.set_question_cards([card])
    rendered = panel.render_active_card()
    # Each line should be ≤60 chars (excluding markup)
    for line in rendered.split("\n"):
        # strip Rich markup for length check
        clean = (
            line.replace("[dim]", "").replace("[/dim]", "")
            .replace("[bold]", "").replace("[/bold]", "").strip()
        )
        if clean and not clean.startswith("▸") and not clean.startswith("─"):
            assert len(clean) <= 62  # small margin for wrapping edge


def test_inputs_panel_notes_row_reachable() -> None:
    """Arrow down past last option lands on notes row."""
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([_make_question_card()])
    q = panel.active_card.questions[0]
    # Navigate past all options to notes row
    for _ in range(len(q.options) + 1):
        panel.select_option(1)
    # Should be on notes row (cursor == len(options))
    # Setting clarification text should work
    panel._notes[0] = "my note"
    answers = panel.get_answers()
    assert answers[0].clarification == "my note"


def test_tab_labels_are_single_words() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(
            Question(text="Strategy: Which pattern?", options=("A", "B"), recommended=0),
            Question(text="Location: Where to cache?", options=("C", "D"), recommended=0),
        ),
    )
    panel.set_question_cards([card])
    rendered = panel.render_active_card()
    assert "Strategy" in rendered
    assert "Location" in rendered
    # No long truncated labels
    assert "Which pattern" not in rendered.split("\n")[0]  # not in tab bar line


def test_context_renders_as_bullets_not_tab() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(Question(text="Q?", options=("A",), recommended=0),),
        context="Research\n• Found 3 patterns\n• No cache exists",
    )
    panel.set_question_cards([card])
    rendered = panel.render_active_card()
    assert "•" in rendered or "Found 3 patterns" in rendered
    assert "[○ Context]" not in rendered  # no context tab
    assert "[● Context]" not in rendered


def test_active_tab_starts_on_first_question() -> None:
    """With context present, active tab starts on Q1 not context."""
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(
            Question(text="Strategy: Which?", options=("LRU", "WT"), recommended=0),
        ),
        context="Research\n• stuff",
    )
    panel.set_question_cards([card])
    rendered = panel.render_active_card()
    assert "LRU" in rendered  # Q1 options visible immediately


# --- notes rendering: wrapped-line indentation ---

NOTES_COL = 11


def _visible(line: str) -> str:
    """Strip Rich markup tags so column positions can be measured."""
    return re.sub(r"\[/?[a-z][a-z ]*\]", "", line)


def _notes_rows(panel) -> list[str]:
    """Visible note rows: the 'notes:' row plus its continuation rows.

    Notes are rendered last, so the block runs to the end of the card.
    """
    rows = [_visible(line) for line in panel.render_active_card().split("\n")]
    start = next(i for i, r in enumerate(rows) if "notes:" in r)
    return rows[start:]


def _panel_with_note(note: str, width: int = 50, editing: bool = False):
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([_make_question_card()])
    panel._notes[0] = note
    panel._editing_notes = editing
    panel._panel_width = lambda: width
    return panel


def test_long_notes_wrap_with_hanging_indent() -> None:
    note = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima"
    rows = _notes_rows(_panel_with_note(note, width=50))
    assert len(rows) > 1, "long note should wrap onto multiple rows"
    for row in rows[1:]:
        assert row.startswith(" " * NOTES_COL)
        assert row[NOTES_COL] != " "
    for row in rows:
        assert len(row) <= 50


def test_notes_explicit_newlines_align_with_first_line() -> None:
    rows = _notes_rows(_panel_with_note("first\nsecond"))
    assert rows[0].index("first") == NOTES_COL
    assert rows[1].index("second") == NOTES_COL


def test_notes_blank_line_preserved() -> None:
    rows = _notes_rows(_panel_with_note("a\n\nb"))
    assert len(rows) == 3
    assert rows[0].strip().endswith("a")
    assert rows[1].strip() == ""
    assert rows[2].strip() == "b"


def test_editing_notes_cursor_on_last_wrapped_line() -> None:
    note = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima"
    rows = _notes_rows(_panel_with_note(note, width=50, editing=True))
    assert len(rows) > 1
    assert rows[-1].endswith("▏")
    assert "▏" not in "".join(rows[:-1])


def test_empty_notes_row_unchanged() -> None:
    assert _notes_rows(_panel_with_note(""))[0].rstrip() == "    notes:"
    assert _notes_rows(_panel_with_note("", editing=True))[0].rstrip() == "  ▸ notes: ▏"


def test_editing_notes_preserves_trailing_space() -> None:
    """Cursor advances when a space is typed; textwrap must not eat it."""
    assert _notes_rows(_panel_with_note("hello ", editing=True))[-1].endswith("hello ▏")
    assert _notes_rows(_panel_with_note("hello  ", editing=True))[-1].endswith("hello  ▏")
    assert _notes_rows(_panel_with_note("a\nb ", editing=True))[-1].endswith("b ▏")
    # no trailing space -> unchanged
    assert _notes_rows(_panel_with_note("hello", editing=True))[-1].endswith("hello▏")


# --- draft preservation across card refreshes ---


def test_new_card_does_not_preempt_active_card() -> None:
    """A new card should join the queue, not replace the card being edited."""
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card1 = _make_question_card("c1", "t1")
    panel.set_question_cards([card1])
    assert panel.active_card.id == "c1"

    # User starts editing card1
    panel.select_option(1)
    panel._notes[0] = "in progress"

    # A second card arrives — set_question_cards is called with both
    card2 = _make_question_card("c2", "t2")
    panel.set_question_cards([card1, card2])

    # c1 must remain active (user was editing it)
    assert panel.active_card.id == "c1"


def test_draft_preserved_when_new_card_arrives() -> None:
    """Selections and notes must survive a set_question_cards refresh."""
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card1 = _make_question_card("c1", "t1")
    panel.set_question_cards([card1])
    panel.select_option(1)
    panel._notes[0] = "my thoughts"

    # Refresh with an additional card
    card2 = _make_question_card("c2", "t2")
    panel.set_question_cards([card1, card2])

    # c1 still active, draft intact
    assert panel.active_card.id == "c1"
    answers = panel.get_answers()
    assert answers[0].selected_option == 1
    assert answers[0].clarification == "my thoughts"


def test_draft_survives_card_navigation() -> None:
    """Switching between cards and back must restore the draft."""
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card1 = _make_question_card("c1", "t1")
    card2 = _make_question_card("c2", "t2")
    panel.set_question_cards([card1, card2])

    # Navigate to c1 and make edits
    panel.navigate_card(-1)
    assert panel.active_card.id == "c1"
    panel.select_option(1)
    panel._notes[0] = "draft on c1"

    # Navigate to c2 and make different edits
    panel.navigate_card(1)
    assert panel.active_card.id == "c2"
    panel.select_option(2)
    panel._notes[0] = "draft on c2"

    # Navigate back to c1 — draft must be restored
    panel.navigate_card(-1)
    assert panel.active_card.id == "c1"
    answers = panel.get_answers()
    assert answers[0].selected_option == 1
    assert answers[0].clarification == "draft on c1"

    # Navigate forward to c2 — that draft must also be intact
    panel.navigate_card(1)
    answers = panel.get_answers()
    assert answers[0].selected_option == 2
    assert answers[0].clarification == "draft on c2"
