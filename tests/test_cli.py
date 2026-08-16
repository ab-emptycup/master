from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.cli.commands import (
    list_tasks,
    stream_events,
    task_history,
    audit_events,
    list_experiences,
    list_learnings,
    hygiene_report,
)
from master.cli.socket import LiveServer


@pytest.fixture
async def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "master.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
async def populated_store(store: Store) -> Store:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t1", "myapp", "done", "feature", "add login"),
    )
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t2", "myapp", "running", "bug", "fix crash"),
    )
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t3", "api", "queued", "feature", "add endpoint"),
    )
    await store.execute(
        "INSERT INTO events (type, task_id, project, data) VALUES (?, ?, ?, ?)",
        ("task_created", "t1", "myapp", json.dumps({"summary": "add login"})),
    )
    await store.execute(
        "INSERT INTO events (type, task_id, project, data) VALUES (?, ?, ?, ?)",
        ("task_completed", "t1", "myapp", json.dumps({"files": 3})),
    )
    await store.execute(
        "INSERT INTO events (type, task_id, project, data) VALUES (?, ?, ?, ?)",
        ("worker_started", "t2", "myapp", json.dumps({"worker": "w1"})),
    )
    await store.execute(
        "INSERT INTO experiences (id, project, role, category, content, source_task_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("e1", "myapp", "worker", "correction", "use composition", "t1"),
    )
    await store.execute(
        "INSERT INTO experiences (id, project, role, category, content, source_task_id) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("e2", "api", "planner", "outcome", "split into smaller tasks", "t3"),
    )
    await store.execute(
        "INSERT INTO learnings (id, project, role, content, confirmed, source_experience_ids) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("l1", "myapp", "worker", "prefer composition over inheritance", 1, "[]"),
    )
    await store.execute(
        "INSERT INTO learnings (id, project, role, content, confirmed, source_experience_ids) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("l2", None, None, "batch questions", 0, "[]"),
    )
    return store


async def test_list_tasks_returns_all(populated_store: Store) -> None:
    result = await list_tasks(populated_store)
    assert len(result) == 3
    ids = {t["id"] for t in result}
    assert ids == {"t1", "t2", "t3"}


async def test_list_tasks_as_json(populated_store: Store) -> None:
    result = await list_tasks(populated_store)
    serialized = json.dumps(result)
    assert "add login" in serialized


async def test_list_tasks_empty(store: Store) -> None:
    result = await list_tasks(store)
    assert result == []


async def test_stream_events(populated_store: Store) -> None:
    result = await stream_events(populated_store, limit=10)
    assert len(result) == 3
    assert result[0]["type"] == "task_created"


async def test_stream_events_with_limit(populated_store: Store) -> None:
    result = await stream_events(populated_store, limit=2)
    assert len(result) == 2


async def test_task_history(populated_store: Store) -> None:
    result = await task_history(populated_store)
    assert len(result) == 3


async def test_task_history_filter_project(populated_store: Store) -> None:
    result = await task_history(populated_store, project="myapp")
    assert len(result) == 2
    assert all(t["project"] == "myapp" for t in result)


async def test_audit_events_all(populated_store: Store) -> None:
    result = await audit_events(populated_store)
    assert len(result) == 3


async def test_audit_events_filter_type(populated_store: Store) -> None:
    result = await audit_events(populated_store, types=["task_created"])
    assert len(result) == 1
    assert result[0]["type"] == "task_created"


async def test_audit_events_filter_task(populated_store: Store) -> None:
    result = await audit_events(populated_store, task_id="t2")
    assert len(result) == 1
    assert result[0]["type"] == "worker_started"


async def test_list_experiences_all(populated_store: Store) -> None:
    result = await list_experiences(populated_store)
    assert len(result) == 2


async def test_list_experiences_filter_project(populated_store: Store) -> None:
    result = await list_experiences(populated_store, project="myapp")
    assert len(result) == 1
    assert result[0]["content"] == "use composition"


async def test_list_experiences_filter_role(populated_store: Store) -> None:
    result = await list_experiences(populated_store, role="planner")
    assert len(result) == 1
    assert result[0]["project"] == "api"


async def test_list_learnings_confirmed_only(populated_store: Store) -> None:
    result = await list_learnings(populated_store, confirmed_only=True)
    assert len(result) == 1
    assert result[0]["content"] == "prefer composition over inheritance"


async def test_list_learnings_all(populated_store: Store) -> None:
    result = await list_learnings(populated_store, confirmed_only=False)
    assert len(result) == 2


async def test_hygiene_report_empty(store: Store) -> None:
    result = await hygiene_report(store)
    assert "sessions" in result
    assert "tasks" in result
    assert "workers" in result
    assert "inbox" in result
    assert result["events_total"] == 0


async def test_hygiene_report_with_data(populated_store: Store) -> None:
    result = await hygiene_report(populated_store)
    assert result["tasks"]["done"] == 1
    assert result["tasks"]["running"] == 1
    assert result["tasks"]["queued"] == 1
    assert result["events_total"] == 3


async def test_live_server_lifecycle() -> None:
    import tempfile
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        socket_path = Path(d) / "m.sock"
        server = LiveServer(socket_path, app=None)
        await server.start()
        assert socket_path.exists()
        await server.stop()
