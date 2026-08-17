"""E2E scenario 26: Stream output format verification."""
from __future__ import annotations

import pytest

from master.events.types import EventType, EventRecord
from master.ui.renderer import StreamRenderer


def _event(
    type: EventType,
    task_id: str = "auth",
    worker_id: str | None = None,
    project: str = "myapp",
    data: dict | None = None,
) -> EventRecord:
    return EventRecord(
        id=1, timestamp="2024-01-01T00:00:00", type=type,
        task_id=task_id, worker_id=worker_id, project=project,
        data=data or {},
    )


@pytest.fixture
def renderer():
    return StreamRenderer()


class TestHiddenEvents:
    def test_session_events_hidden(self, renderer):
        for et in [EventType.SESSION_CREATED, EventType.SESSION_RELEASED,
                    EventType.SESSION_FAILED, EventType.SESSION_REAPED]:
            assert renderer.render(_event(et)) is None

    def test_internal_events_hidden(self, renderer):
        for et in [EventType.CLEANUP_COMPLETE, EventType.REBASE_STARTED,
                    EventType.REBASE_RESOLVED, EventType.INPUT_RECEIVED,
                    EventType.INPUT_BATCHED, EventType.TASK_CREATED,
                    EventType.TASK_QUEUED, EventType.WORKER_PROGRESS]:
            assert renderer.render(_event(et)) is None

    def test_learning_internal_hidden(self, renderer):
        assert renderer.render(_event(EventType.EXPERIENCE_RECORDED)) is None
        assert renderer.render(_event(EventType.LEARNING_EXTRACTED)) is None


class TestVisibleEvents:
    def test_task_completed(self, renderer):
        line = renderer.render(_event(EventType.TASK_COMPLETED))
        assert line is not None
        assert "✓" in line
        assert "done" in line

    def test_task_failed(self, renderer):
        line = renderer.render(_event(EventType.TASK_FAILED, data={"reason": "security issue"}))
        assert line is not None
        assert "✗" in line
        assert "security issue" in line

    def test_merge_few_files(self, renderer):
        line = renderer.render(_event(
            EventType.MERGE_COMPLETE,
            data={"files": ["routes.py", "models.py", "config.py"]},
        ))
        assert line is not None
        assert "merged" in line
        assert "routes.py" in line
        assert "models.py" in line

    def test_merge_many_files(self, renderer):
        line = renderer.render(_event(
            EventType.MERGE_COMPLETE,
            data={"files": ["a.py", "b.py", "c.py", "d.py", "e.py"]},
        ))
        assert line is not None
        assert "5 files" in line
        assert "a.py" not in line

    def test_plan_choices(self, renderer):
        line = renderer.render(_event(
            EventType.PLAN_CREATED,
            data={"choices": "using JWT, session table, 15min expiry"},
        ))
        assert line is not None
        assert "JWT" in line

    def test_workers_spawned(self, renderer):
        line = renderer.render(_event(
            EventType.WORKER_STARTED,
            worker_id="2",
            data={"summary": "extract the session pool"},
        ))
        assert line is not None
        assert "extract the session pool" in line

    def test_worker_escalation(self, renderer):
        line = renderer.render(_event(
            EventType.WORKER_ESCALATION,
            worker_id="2",
            data={"message": "circular import in models, refactored"},
        ))
        assert line is not None
        assert "circular import" in line

    def test_rebase_conflict(self, renderer):
        line = renderer.render(_event(
            EventType.REBASE_CONFLICT,
            data={"error": "CONFLICT (content): merge conflict in config.py"},
        ))
        assert line is not None
        assert "merge conflict in config.py" in line
        assert "?" not in line

    def test_questions_queued(self, renderer):
        line = renderer.render(_event(
            EventType.QUESTIONS_QUEUED,
            data={"count": 2},
        ))
        assert line is not None
        assert "?" in line
        assert "2 questions waiting" in line


class TestColonAlignment:
    def test_short_task_id_aligned(self, renderer):
        """Task IDs shorter than the column width get padded to the same colon position."""
        line = renderer.render(_event(EventType.TASK_COMPLETED, task_id="auth"))
        assert ": " in line
        colon_pos = line.index(": ")
        line2 = renderer.render(_event(EventType.TASK_COMPLETED, task_id="api-v2"))
        colon_pos2 = line2.index(": ")
        assert colon_pos == colon_pos2


class TestColorCodes:
    def test_green_completions(self, renderer):
        assert "\033[32m" in renderer.render(_event(EventType.TASK_COMPLETED))
        assert "\033[32m" in renderer.render(_event(EventType.MERGE_COMPLETE, data={"files": ["a.py"]}))

    def test_red_failures(self, renderer):
        assert "\033[31m" in renderer.render(_event(EventType.TASK_FAILED, data={"reason": "err"}))
        assert "\033[31m" in renderer.render(_event(EventType.REBASE_CONFLICT, data={"ours": "a", "theirs": "b"}))

    def test_cyan_planner_choices(self, renderer):
        assert "\033[36m" in renderer.render(_event(EventType.PLAN_CREATED, data={"choices": "x"}))

    def test_yellow_attention(self, renderer):
        assert "\033[33m" in renderer.render(_event(EventType.WORKER_ESCALATION, worker_id="1", data={"message": "x"}))
        assert "\033[33m" in renderer.render(_event(EventType.QUESTIONS_QUEUED, data={"count": 1}))

    def test_reset_at_end(self, renderer):
        line = renderer.render(_event(EventType.TASK_COMPLETED))
        assert line.endswith("\033[0m")


class TestNoLineWrapping:
    def test_single_line(self, renderer):
        line = renderer.render(_event(EventType.TASK_COMPLETED))
        assert "\n" not in line

    def test_long_message_no_wrap(self, renderer):
        line = renderer.render(_event(
            EventType.PLAN_CREATED,
            data={"choices": "a" * 200},
        ))
        assert "\n" not in line
