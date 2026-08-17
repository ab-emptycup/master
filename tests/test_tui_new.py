from __future__ import annotations

import pytest

from master.core.entities import Question, Answer, CompoundCard
from master.core.enums import InboxStatus
from master.events.types import EventRecord, EventType
from master.ui.app import MasterTUI
from master.ui.stream_panel import StreamPanel
from master.ui.inbox_panel import InboxPanel
from master.ui.input_panel import InputPanel


def _make_card(
    card_id: str = "c1",
    task_id: str = "auth",
    questions: tuple[Question, ...] | None = None,
) -> CompoundCard:
    if questions is None:
        questions = (
            Question(
                text="Session storage?",
                options=("JWT", "opaque", "other"),
                recommended=0,
                followups={},
            ),
            Question(
                text="Token expiry?",
                options=("1h", "24h", "custom"),
                recommended=0,
                followups={},
            ),
        )
    return CompoundCard(
        id=card_id,
        task_id=task_id,
        questions=questions,
        answers=(),
        status=InboxStatus.PENDING,
    )


def _noop_input(text: str) -> None:
    pass


def _noop_answer(card_id: str, answers: list) -> None:
    pass


def _make_tui(
    on_input=None,
    on_answer=None,
) -> MasterTUI:
    return MasterTUI(
        on_input=on_input or _noop_input,
        on_answer=on_answer or _noop_answer,
    )


@pytest.mark.asyncio
async def test_tui_has_three_panels():
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        assert app.query_one(StreamPanel) is not None
        assert app.query_one(InboxPanel) is not None
        assert app.query_one(InputPanel) is not None


@pytest.mark.asyncio
async def test_inbox_hidden_when_empty():
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        inbox = app.query_one(InboxPanel)
        assert not inbox.has_class("has-cards")


@pytest.mark.asyncio
async def test_inbox_shows_when_cards_added():
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        inbox = app.query_one(InboxPanel)
        inbox.set_cards([_make_card()])
        await pilot.pause()
        assert inbox.has_class("has-cards")


@pytest.mark.asyncio
async def test_stream_panel_appends_text():
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        stream = app.query_one(StreamPanel)
        stream.append_line("▸ auth          : 3 workers planned")
        await pilot.pause()


@pytest.mark.asyncio
async def test_input_mode_toggles():
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        input_panel = app.query_one(InputPanel)
        assert input_panel.mode == "task"
        input_panel.toggle_mode()
        assert input_panel.mode == "inbox"
        input_panel.toggle_mode()
        assert input_panel.mode == "task"


@pytest.mark.asyncio
async def test_input_sends_text():
    received = []

    def on_input(text: str) -> None:
        received.append(text)

    app = _make_tui(on_input=on_input)
    async with app.run_test(size=(80, 24)) as pilot:
        input_panel = app.query_one(InputPanel)
        input_panel.mode = "task"
        input_panel.set_text("hello world")
        await pilot.pause()
        input_panel.action_submit()
        await pilot.pause()
        assert "hello world" in received


@pytest.mark.asyncio
async def test_inbox_card_renders_questions():
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        inbox = app.query_one(InboxPanel)
        card = _make_card()
        inbox.set_cards([card])
        await pilot.pause()
        rendered = inbox.render_card(card)
        assert "Session storage?" in rendered
        assert "Token expiry?" in rendered


@pytest.mark.asyncio
async def test_inbox_card_voice_mode():
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        inbox = app.query_one(InboxPanel)
        inbox.voice_mode = True
        card = _make_card()
        rendered = inbox.render_card(card)
        assert "a." in rendered
        assert "b." in rendered


@pytest.mark.asyncio
async def test_inbox_submit_answers():
    submitted = []

    def on_answer(card_id: str, answers: list) -> None:
        submitted.append((card_id, answers))

    app = _make_tui(on_answer=on_answer)
    async with app.run_test(size=(80, 24)) as pilot:
        inbox = app.query_one(InboxPanel)
        inbox.set_cards([_make_card()])
        await pilot.pause()
        answers = inbox.submit_answers()
        await pilot.pause()
        assert len(answers) == 2
        assert answers[0].question_index == 0
        assert answers[0].selected_option == 0


@pytest.mark.asyncio
async def test_inbox_option_navigation():
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        inbox = app.query_one(InboxPanel)
        inbox.set_cards([_make_card()])
        await pilot.pause()
        inbox.select_option(1)
        rendered = inbox.render_card(inbox.active_card)
        assert "● opaque" in rendered
        assert "○ JWT" in rendered


@pytest.mark.asyncio
async def test_inbox_multi_select():
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        inbox = app.query_one(InboxPanel)
        card = CompoundCard(
            id="card-ms",
            task_id="auth",
            questions=(Question(
                text="Which features?",
                options=("logging", "metrics", "tracing"),
                recommended=0,
                multi_select=True,
            ),),
        )
        inbox.set_cards([card])
        await pilot.pause()

        # Toggle two options
        inbox._selections[0] = 0
        inbox.toggle_option()
        inbox._selections[0] = 2
        inbox.toggle_option()

        rendered = inbox.render_card(inbox.active_card)
        assert "☑ logging" in rendered
        assert "☐ metrics" in rendered
        assert "☑ tracing" in rendered

        answers = inbox.submit_answers()
        assert answers[0].selected_options == (0, 2)


@pytest.mark.asyncio
async def test_inbox_space_toggles_single_select():
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        inbox = app.query_one(InboxPanel)
        inbox.set_cards([_make_card()])
        await pilot.pause()
        inbox.select_option(1)
        inbox.toggle_option()
        answers = inbox.submit_answers()
        assert answers[0].selected_option == 1


@pytest.mark.asyncio
async def test_inbox_up_down_navigates_options():
    """Up/down arrows move between options within a question."""
    app = _make_tui()
    async with app.run_test(size=(80, 24)) as pilot:
        inbox = app.query_one(InboxPanel)
        inbox.set_cards([_make_card()])
        inbox.focus()
        await pilot.pause()
        await pilot.press("down")
        assert inbox._selections.get(0, 0) == 1
