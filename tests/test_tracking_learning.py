from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from master.core.models import SessionRole
from master.learning.meta import MetaLearner
from master.learning.preferences import PreferenceStore
from master.learning.project import ProjectLearner
from master.tracking.backlog import Backlog, BacklogStore
from master.tracking.tasks import Task, TaskKind, TaskSource, TaskState


def test_backlog_round_trip(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "alpha.md", "alpha")
    task = Task.create(
        "Fix auth",
        "Handle the null token.\nRun auth tests.",
        TaskKind.BUG,
        TaskSource.USER,
        120,
    )

    backlog.add(task)
    restored = backlog.get(task.id)

    assert restored == task
    assert "## [queued]" in backlog.path.read_text(encoding="utf-8")


def test_backlog_escapes_task_like_description_headings(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "alpha.md", "alpha")
    description = "Context\n## [queued] example - This is documentation"
    task = Task.create("Document format", description)

    backlog.add(task)

    assert backlog.get(task.id).description == description


def test_task_create_normalizes_and_requires_title() -> None:
    assert Task.create("  Multi\nline  title ").title == "Multi line title"
    with pytest.raises(ValueError, match="cannot be empty"):
        Task.create("  \n")


def test_task_state_machine() -> None:
    task = Task.create("Feature")

    started = task.transition(TaskState.STARTED)
    assert started.state is TaskState.STARTED
    assert started.transition(TaskState.DONE).state is TaskState.DONE
    with pytest.raises(ValueError, match="invalid task transition"):
        task.transition(TaskState.DONE)


def test_backlog_eligibility_and_priority(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "alpha.md", "alpha")
    blocker = Task.create("First", priority=20)
    dependent = Task.create("Second", priority=200, blockers=(blocker.id,))
    independent = Task.create("Urgent", priority=100)
    backlog.save([blocker, dependent, independent])

    assert [task.id for task in backlog.eligible()] == [independent.id, blocker.id]
    backlog.transition(blocker.id, TaskState.STARTED)
    backlog.transition(blocker.id, TaskState.DONE)
    assert [task.id for task in backlog.eligible()] == [dependent.id, independent.id]


def test_backlog_store_repairs_holds(tmp_path: Path) -> None:
    store = BacklogStore(tmp_path)
    first = Task.create("First")
    second = Task.create("Second", blockers=(first.id,))
    store.for_project("alpha").save([first, second])

    store.repair_holds("alpha")

    assert store.for_project("alpha").get(first.id).holds == (second.id,)


def test_backlog_removes_failed_tasks_and_repairs_references(tmp_path: Path) -> None:
    backlog = Backlog(tmp_path / "alpha.md", "alpha")
    failed = Task.create("Failed", source=TaskSource.MANAGER).transition(TaskState.STARTED)
    failed = failed.transition(TaskState.FAILED)
    blocker = replace(Task.create("Blocker"), holds=(failed.id,))
    dependent = Task.create("Dependent", blockers=(failed.id, blocker.id))
    backlog.save([failed, blocker, dependent])

    assert backlog.remove_failed() == (failed.id,)

    restored = backlog.load()
    assert [task.id for task in restored] == [blocker.id, dependent.id]
    assert restored[0].holds == (dependent.id,)
    assert restored[1].blockers == (blocker.id,)
    assert failed.id not in backlog.path.read_text(encoding="utf-8")


def test_backlog_failed_cleanup_does_not_rewrite_unchanged_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backlog = Backlog(tmp_path / "alpha.md", "alpha")
    backlog.save([Task.create("Unchanged")])

    monkeypatch.setattr(backlog, "save", lambda tasks: pytest.fail("unexpected rewrite"))

    assert backlog.remove_failed() == ()


def test_backlog_rejects_missing_fields(tmp_path: Path) -> None:
    path = tmp_path / "broken.md"
    path.write_text("# broken\n\n## [queued] id - Title\n- kind: bug\n", encoding="utf-8")

    with pytest.raises(ValueError, match="missing fields"):
        Backlog(path, "broken").load()


def test_preference_store_scopes_role_and_project(tmp_path: Path) -> None:
    store = PreferenceStore(tmp_path)
    store.record("alpha", SessionRole.WORKER, "Always run unit tests")

    assert "Always run unit tests" in store.load("alpha", SessionRole.WORKER)
    assert store.load("alpha", SessionRole.MANAGER) == ""
    assert "learned preferences" in store.prompt("alpha", SessionRole.WORKER)


def test_project_learner_selects_scope(tmp_path: Path) -> None:
    store = PreferenceStore(tmp_path)
    learner = ProjectLearner(store)

    assert learner.record("alpha", "the implementation worker should test") is SessionRole.WORKER
    assert learner.record("alpha", "plan smaller steps") == "planner"


def test_meta_learner_records_machine_and_human_formats(tmp_path: Path) -> None:
    learner = MetaLearner(tmp_path)
    learner.record("notify less", "nudge", effect_id="effect-1")
    learner.record("notify less", "nudge", effect_id="effect-1")

    rows = learner.log_path.read_text(encoding="utf-8").splitlines()
    row = json.loads(rows[0])
    assert len(rows) == 1
    assert row["category"] == "nudge"
    assert row["effect_id"] == "effect-1"
    assert "notify less" in learner.prompt()
