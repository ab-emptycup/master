from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.core.enums import Role, WorkerStatus, EscalationType
from master.core.entities import Worker, WorkerBrief
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.roles.worker import WorkerManager, WorkerResult, EscalationEvent
from master.sessions.pool import SessionPool


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        await s.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t1", "myapp", "running", "feature", "test"),
        )
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def mock_pool() -> SessionPool:
    pool = MagicMock(spec=SessionPool)
    pool.acquire = AsyncMock(
        return_value=MagicMock(id="sess-1", role=Role.WORKER, port=8080)
    )
    pool.release = AsyncMock()
    pool.send = AsyncMock(return_value='{"status": "done", "summary": "implemented auth", "files": ["auth.py"]}')
    return pool


@pytest.fixture
def wm(store: Store, bus: EventBus, mock_pool: SessionPool) -> WorkerManager:
    return WorkerManager(store, bus, mock_pool)


@pytest.fixture
def brief() -> WorkerBrief:
    return WorkerBrief(
        worker_id="w1", task_id="t1", summary="implement auth endpoint",
        files=("auth.py", "routes.py"), depends_on=(),
    )


@pytest.mark.asyncio
async def test_spawn_creates_worker_record(wm: WorkerManager, brief: WorkerBrief) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    assert worker.id == "w1"
    assert worker.task_id == "t1"
    assert worker.status == WorkerStatus.STARTING


@pytest.mark.asyncio
async def test_spawn_persists_to_db(wm: WorkerManager, brief: WorkerBrief, store: Store) -> None:
    await wm.spawn(brief, Path("/tmp/wt"))
    row = await store.fetch_one("SELECT * FROM workers WHERE id = ?", ("w1",))
    assert row is not None
    assert row["task_id"] == "t1"


@pytest.mark.asyncio
async def test_run_returns_success_result(wm: WorkerManager, brief: WorkerBrief) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    result = await wm.run(worker)
    assert result.success is True
    assert result.worker_id == "w1"
    assert "auth" in result.summary


@pytest.mark.asyncio
async def test_run_emits_worker_events(wm: WorkerManager, brief: WorkerBrief, bus: EventBus) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    await wm.run(worker)
    started = await bus.query(types=[EventType.WORKER_STARTED])
    assert len(started) >= 1
    completed = await bus.query(types=[EventType.WORKER_COMPLETE])
    assert len(completed) >= 1


@pytest.mark.asyncio
async def test_run_handles_failure(
    wm: WorkerManager, brief: WorkerBrief, mock_pool: SessionPool,
) -> None:
    mock_pool.send = AsyncMock(side_effect=RuntimeError("session died"))
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    result = await wm.run(worker)
    assert result.success is False
    assert result.error is not None


@pytest.mark.asyncio
async def test_run_updates_status_in_db(wm: WorkerManager, brief: WorkerBrief, store: Store) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    await wm.run(worker)
    row = await store.fetch_one("SELECT status FROM workers WHERE id = ?", ("w1",))
    assert row["status"] == WorkerStatus.DONE.value


@pytest.mark.asyncio
async def test_run_handles_escalation(wm: WorkerManager, brief: WorkerBrief, mock_pool: SessionPool, bus: EventBus) -> None:
    mock_pool.send = AsyncMock(return_value='{"status": "escalation", "escalation_type": "need_clarification", "message": "what auth method?", "files": []}')
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    result = await wm.run(worker)
    assert result.success is False
    escalations = await bus.query(types=[EventType.WORKER_ESCALATION])
    assert len(escalations) >= 1


@pytest.mark.asyncio
async def test_run_worker_blocked_status_on_escalation(wm: WorkerManager, brief: WorkerBrief, mock_pool: SessionPool, store: Store) -> None:
    mock_pool.send = AsyncMock(return_value='{"status": "escalation", "escalation_type": "scope_larger", "message": "task is bigger", "files": []}')
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    await wm.run(worker)
    row = await store.fetch_one("SELECT status FROM workers WHERE id = ?", ("w1",))
    assert row["status"] == WorkerStatus.BLOCKED.value


@pytest.mark.asyncio
async def test_escalation_event_dataclass() -> None:
    event = EscalationEvent(
        worker_id="w1",
        type=EscalationType.NEED_CLARIFICATION,
        message="what method?",
        data={"context": "auth"},
    )
    assert event.worker_id == "w1"
    assert event.type == EscalationType.NEED_CLARIFICATION
    assert event.data["context"] == "auth"


@pytest.mark.asyncio
async def test_worker_result_with_deviations() -> None:
    result = WorkerResult(
        worker_id="w1", success=True, summary="done",
        files_changed=["a.py"], deviations=["refactored circular import"],
    )
    assert len(result.deviations) == 1
    assert result.deviations[0] == "refactored circular import"


@pytest.mark.asyncio
async def test_get_status(wm: WorkerManager, brief: WorkerBrief, store: Store) -> None:
    await wm.spawn(brief, Path("/tmp/wt"))
    status = await wm.get_status("w1")
    assert status == WorkerStatus.STARTING


@pytest.mark.asyncio
async def test_run_writes_session_id_to_db(wm: WorkerManager, brief: WorkerBrief, store: Store) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    await wm.run(worker)
    row = await store.fetch_one("SELECT session_id FROM workers WHERE id = ?", ("w1",))
    assert row["session_id"] == "sess-1"


@pytest.mark.asyncio
async def test_run_failure_returns_session_id(
    wm: WorkerManager, brief: WorkerBrief, mock_pool: SessionPool,
) -> None:
    mock_pool.send = AsyncMock(side_effect=RuntimeError("session died"))
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    result = await wm.run(worker)
    assert result.success is False
    assert result.session_id == "sess-1"


@pytest.mark.asyncio
async def test_send_message_uses_db_session_id(wm: WorkerManager, brief: WorkerBrief, mock_pool: SessionPool) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    await wm.run(worker)
    mock_pool.send = AsyncMock(return_value="ok")
    resp = await wm.send_message("w1", "continue")
    mock_pool.send.assert_called_once_with("sess-1", "continue")
    assert resp == "ok"
