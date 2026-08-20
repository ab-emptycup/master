"""Tests for task scope field."""
from __future__ import annotations

from pathlib import Path

import pytest


def test_task_has_scope_field():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        summary="test",
    )
    assert hasattr(task, "scope")
    assert isinstance(task.scope, tuple)


def test_default_scope():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        summary="test",
    )
    assert task.scope == ("plan", "implement", "review")


def test_explicit_scope_overrides_default():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        summary="test",
        scope=("explore", "design", "plan", "implement", "review"),
    )
    assert task.scope == ("explore", "design", "plan", "implement", "review")


def test_explore_only_scope():
    from master.core.entities import Task
    from master.core.enums import TaskStatus

    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        summary="test",
        scope=("explore",),
    )
    assert task.scope == ("explore",)


@pytest.mark.asyncio
async def test_scope_column_in_db(tmp_path: Path):
    from master.db.schema import initialize
    from master.db.store import Store

    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        cols = [r["name"] for r in await store.fetch_all("PRAGMA table_info(tasks)")]
        assert "scope" in cols
