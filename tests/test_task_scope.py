"""Tests for brainstorm task kind and task scope field."""
from __future__ import annotations

from pathlib import Path

import pytest

from master.core.enums import TaskKind


def test_brainstorm_is_valid_task_kind():
    assert TaskKind.BRAINSTORM == "brainstorm"


def test_task_has_scope_field():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.FEATURE, summary="test",
    )
    assert hasattr(task, "scope")
    assert isinstance(task.scope, tuple)


def test_feature_default_scope():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.FEATURE, summary="test",
    )
    assert task.scope == ("plan", "implement", "review")


def test_bug_default_scope():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.BUG, summary="test",
    )
    assert task.scope == ("plan", "implement", "review")


def test_brainstorm_default_scope():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.BRAINSTORM, summary="test",
    )
    assert task.scope == ("explore", "design")


def test_research_default_scope():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.RESEARCH, summary="test",
    )
    assert task.scope == ("explore",)


def test_chore_default_scope():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.CHORE, summary="test",
    )
    assert task.scope == ("plan", "implement", "review")


def test_explicit_scope_overrides_default():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.FEATURE, summary="test",
        scope=("explore", "design", "plan", "implement", "review"),
    )
    assert task.scope == ("explore", "design", "plan", "implement", "review")


@pytest.mark.asyncio
async def test_scope_column_in_db(tmp_path: Path):
    from master.db.schema import initialize
    from master.db.store import Store

    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        cols = [r["name"] for r in await store.fetch_all("PRAGMA table_info(tasks)")]
        assert "scope" in cols
