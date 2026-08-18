"""TUI rendering tests — verify layout, visibility, and interaction."""
from __future__ import annotations

import pytest
from textual.widgets import Static

from master.ui.app import MasterTUI
from master.ui.input_panel import InputPanel
from master.ui.stream_panel import StreamPanel

SCREEN_SIZE = (120, 30)


@pytest.fixture
def received():
    return []


@pytest.fixture
def app(received):
    async def on_input(text):
        received.append(text)

    return MasterTUI(on_input=on_input)


async def test_all_panels_visible(app):
    async with app.run_test(size=SCREEN_SIZE):
        stream = app.query_one("#stream", StreamPanel)
        queue = app.query_one("#task-queues")
        inp = app.query_one("#task-input", InputPanel)

        assert stream.region.height > 0, "stream panel not visible"
        assert queue.region.height > 0, "queue panel not visible"
        assert inp.region.height > 0, "input panel not visible"


async def test_input_panel_below_stream(app):
    async with app.run_test(size=SCREEN_SIZE):
        stream = app.query_one("#stream", StreamPanel)
        inp = app.query_one("#task-input", InputPanel)

        assert inp.region.y > stream.region.y, "input should be below stream"


async def test_input_panel_on_screen(app):
    async with app.run_test(size=SCREEN_SIZE):
        inp = app.query_one("#task-input", InputPanel)
        _, screen_h = SCREEN_SIZE
        bottom = inp.region.y + inp.region.height

        assert bottom <= screen_h, f"input panel bottom ({bottom}) exceeds screen ({screen_h})"


async def test_two_column_layout(app):
    async with app.run_test(size=SCREEN_SIZE):
        left_pane = app.query_one("#left-pane")
        inputs_pane = app.query_one("#inputs-pane")

        assert left_pane.region.width > 0
        assert inputs_pane.region.width > 0
        assert inputs_pane.region.x > left_pane.region.x, "inputs should be right of left-pane"


async def test_queue_above_stream(app):
    async with app.run_test(size=SCREEN_SIZE):
        stream_pane = app.query_one("#stream-pane")
        queue_pane = app.query_one("#queue-pane")

        assert stream_pane.region.width > 0
        assert queue_pane.region.width > 0
        assert queue_pane.region.y < stream_pane.region.y, "queue should be above stream"


async def test_enter_submits_input(app, received):
    async with app.run_test(size=SCREEN_SIZE) as pilot:
        await pilot.press("h", "i")
        await pilot.press("enter")

        assert received == ["hi"]
        inp = app.query_one("#task-input", InputPanel)
        assert inp.text == "", "input should clear after submit"


async def test_shift_enter_inserts_newline(app, received):
    async with app.run_test(size=SCREEN_SIZE) as pilot:
        await pilot.press("a")
        await pilot.press("shift+enter")
        await pilot.press("b")

        inp = app.query_one("#task-input", InputPanel)
        assert "\n" in inp.text
        assert received == [], "shift+enter should not submit"


async def test_add_event_shows_in_stream(app):
    async with app.run_test(size=SCREEN_SIZE):
        app.add_event(None, "hello world")

        stream = app.query_one("#stream", StreamPanel)
        assert len(stream.lines) > 0


async def test_long_stream_events_wrap_without_horizontal_scrolling(app):
    async with app.run_test(size=(80, 24)) as pilot:
        app.add_event(None, "long stream event " * 20)
        await pilot.pause()

        stream = app.query_one("#stream", StreamPanel)
        assert len(stream.lines) > 1
        assert all(
            line.cell_length <= stream.scrollable_content_region.width
            for line in stream.lines
        )
        assert not stream.show_horizontal_scrollbar


async def test_clear_stream(app):
    async with app.run_test(size=SCREEN_SIZE):
        app.add_event(None, "line 1")
        app.add_event(None, "line 2")
        app.clear_stream()

        stream = app.query_one("#stream", StreamPanel)
        assert len(stream.lines) == 0


async def test_update_task_queue(app):
    async with app.run_test(size=SCREEN_SIZE):
        app.update_task_queue("▸ myproject\n  queued  fix the thing")
        queue = app.query_one("#task-queues")
        assert len(queue.lines) > 0


async def test_queue_project_filter_defaults_to_all():
    app = MasterTUI(projects=("alpha", "beta"))

    async with app.run_test(size=SCREEN_SIZE):
        heading = app.query_one("#queue-heading", Static)

        assert str(heading.render()) == "QUEUE — All"


async def test_ctrl_p_cycles_queue_project_and_returns_to_all():
    selected = []

    async def on_queue_project(project):
        selected.append(project)

    app = MasterTUI(
        projects=("alpha", "beta"),
        on_queue_project=on_queue_project,
    )

    async with app.run_test(size=SCREEN_SIZE) as pilot:
        heading = app.query_one("#queue-heading", Static)

        await pilot.press("ctrl+p")
        await pilot.pause()
        assert str(heading.render()) == "QUEUE — alpha"

        await pilot.press("ctrl+p")
        await pilot.pause()
        assert str(heading.render()) == "QUEUE — beta"

        await pilot.press("ctrl+p")
        await pilot.pause()
        assert str(heading.render()) == "QUEUE — All"
        assert selected == ["alpha", "beta", None]


async def test_route_failed_shows_reason_in_stream():
    """ROUTE_FAILED events should render with a visible reason, never empty."""
    from master.events.types import EventRecord, EventType
    from master.ui.renderer import StreamRenderer

    renderer = StreamRenderer()

    record = EventRecord(
        id=1, timestamp="2026-01-01", type=EventType.ROUTE_FAILED,
        task_id=None, worker_id=None, project=None,
        data={"reason": ""},
    )
    rendered = renderer.render(record)
    assert rendered is not None
    # The rendered text after "system" should contain a non-empty reason
    assert ":" in rendered
    after_colon = rendered.split(":", 1)[1].strip()
    # Remove ANSI codes for comparison
    import re
    clean = re.sub(r'\x1b\[[0-9;]*m', '', after_colon).strip()
    assert len(clean) > 0, f"route_failed should never render with empty reason, got: {rendered!r}"


async def test_submitted_input_echoed_in_stream(app, received):
    """User input should appear in the stream as confirmation."""
    async with app.run_test(size=SCREEN_SIZE) as pilot:
        await pilot.press("f", "i", "x", " ", "b", "u", "g")
        await pilot.press("enter")

        assert received == ["fix bug"], "input should be submitted"
        stream = app.query_one("#stream", StreamPanel)
        assert len(stream.lines) > 0, "submitted input should echo in stream"


async def test_ctrl_q_exits(app):
    async with app.run_test(size=SCREEN_SIZE) as pilot:
        await pilot.press("ctrl+q")
        # If we get here without hanging, ctrl+q worked
