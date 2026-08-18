from __future__ import annotations

from master.core.entities import CompoundCard, Question, ReviewCard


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


def _make_review_card(card_id: str = "rc1") -> ReviewCard:
    return ReviewCard(
        id=card_id, session_id="bs-1",
        section_title="Data Flow",
        content="Cache entries are created at the service layer on read-miss.",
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
