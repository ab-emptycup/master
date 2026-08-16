from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.hygiene.diagnosis import Diagnosis, diagnose_task, diagnose_worker


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "diag.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.mark.asyncio
async def test_diagnose_task_dead_pid(store, bus):
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, planner_session) VALUES (?, ?, ?, ?, ?)",
        ("t1", "myapp", "running", "test", "s1"),
    )
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status, task_id) VALUES (?, ?, ?, ?, ?, ?)",
        ("s1", "planner", 99999, 8080, "active", "t1"),
    )
    with patch("master.hygiene.diagnosis._pid_alive", return_value=False):
        d = await diagnose_task(store, bus, None, {"id": "t1", "planner_session": "s1"}, None)
    assert d.root_cause == "planner_crashed"
    assert d.recommended_action == "retry"
    assert "99999" in d.detail


@pytest.mark.asyncio
async def test_diagnose_task_alive_pid_recent_events(store, bus):
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, planner_session) VALUES (?, ?, ?, ?, ?)",
        ("t2", "myapp", "running", "test", "s2"),
    )
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status, task_id) VALUES (?, ?, ?, ?, ?, ?)",
        ("s2", "planner", 99998, 8081, "active", "t2"),
    )
    await bus.emit(EventType.WORKER_STARTED, task_id="t2")
    with patch("master.hygiene.diagnosis._pid_alive", return_value=True):
        d = await diagnose_task(store, bus, None, {"id": "t2", "planner_session": "s2"}, None)
    assert d.root_cause == "still_working"
    assert d.recommended_action == "ignore"


@pytest.mark.asyncio
async def test_diagnose_task_recent_events_no_session(store, bus):
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t2b", "myapp", "running", "test"),
    )
    await bus.emit(EventType.WORKER_STARTED, task_id="t2b")
    d = await diagnose_task(store, bus, None, {"id": "t2b"}, None)
    assert d.root_cause == "still_working"
    assert d.recommended_action == "ignore"


@pytest.mark.asyncio
async def test_diagnose_task_awaiting_user(store, bus):
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t3", "myapp", "planning", "test"),
    )
    await store.execute(
        "INSERT INTO inbox (id, task_id, questions, status) VALUES (?, ?, ?, ?)",
        ("c1", "t3", "[]", "pending"),
    )
    d = await diagnose_task(store, bus, None, {"id": "t3"}, None)
    assert d.root_cause == "awaiting_user"
    assert d.recommended_action == "renotify"
    assert "c1" in d.detail


@pytest.mark.asyncio
async def test_diagnose_task_deadlock(store, bus):
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t4", "myapp", "running", "test"),
    )
    d = await diagnose_task(store, bus, None, {"id": "t4"}, None)
    assert d.root_cause == "deadlock"
    assert d.recommended_action == "fail"


@pytest.mark.asyncio
async def test_diagnose_worker_dead_session(store, bus):
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t5", "myapp", "running", "test"),
    )
    await store.execute(
        "INSERT INTO workers (id, task_id, status, brief_summary, session_id) VALUES (?, ?, ?, ?, ?)",
        ("w1", "t5", "running", "do stuff", "s5"),
    )
    await store.execute(
        "INSERT INTO sessions (id, role, pid, port, status, task_id) VALUES (?, ?, ?, ?, ?, ?)",
        ("s5", "worker", 88888, 9090, "active", "t5"),
    )
    with patch("master.hygiene.diagnosis._pid_alive", return_value=False):
        d = await diagnose_worker(store, bus, None, {"id": "w1", "task_id": "t5", "session_id": "s5"}, None)
    assert d.root_cause == "session_crashed"
    assert d.recommended_action == "fail"


@pytest.mark.asyncio
async def test_diagnose_worker_recent_events(store, bus):
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t6", "myapp", "running", "test"),
    )
    await store.execute(
        "INSERT INTO workers (id, task_id, status, brief_summary) VALUES (?, ?, ?, ?)",
        ("w2", "t6", "running", "do stuff"),
    )
    await bus.emit(EventType.WORKER_PROGRESS, task_id="t6", worker_id="w2")
    d = await diagnose_worker(store, bus, None, {"id": "w2", "task_id": "t6"}, None)
    assert d.root_cause == "still_working"
    assert d.recommended_action == "ignore"


@pytest.mark.asyncio
async def test_diagnose_worker_deadlock(store, bus):
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t7", "myapp", "running", "test"),
    )
    await store.execute(
        "INSERT INTO workers (id, task_id, status, brief_summary) VALUES (?, ?, ?, ?)",
        ("w3", "t7", "running", "do stuff"),
    )
    d = await diagnose_worker(store, bus, None, {"id": "w3", "task_id": "t7"}, None)
    assert d.root_cause == "worker_deadlock"
    assert d.recommended_action == "fail"


def test_diagnosis_is_frozen():
    d = Diagnosis(task_id="t1", root_cause="test", detail="x", recommended_action="fail")
    with pytest.raises(AttributeError):
        d.root_cause = "changed"


def test_diagnosis_fields():
    d = Diagnosis(task_id="t1", root_cause="planner_crashed", detail="pid gone", recommended_action="retry")
    assert d.task_id == "t1"
    assert d.root_cause == "planner_crashed"
    assert d.detail == "pid gone"
    assert d.recommended_action == "retry"
