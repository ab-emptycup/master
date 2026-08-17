from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.core.enums import Role, SessionStatus
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.sessions.pool import SessionPool
from master.sessions.client import OpenCodeClient


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def mock_client() -> OpenCodeClient:
    client = MagicMock(spec=OpenCodeClient)
    client.start_server = AsyncMock(return_value=(12345, 8080))
    client.stop_server = AsyncMock()
    client.create_session = AsyncMock(return_value="sess-001")
    client.send = AsyncMock(return_value="response text")
    client.abort = AsyncMock()
    client.health = AsyncMock(return_value=True)
    return client


@pytest.fixture
def pool(store: Store, bus: EventBus, mock_client: OpenCodeClient) -> SessionPool:
    return SessionPool(store, bus, mock_client, warmup_count=2)


@pytest.mark.asyncio
async def test_warmup_creates_sessions(pool: SessionPool, mock_client: OpenCodeClient) -> None:
    await pool.warmup()
    assert mock_client.start_server.call_count == 2


@pytest.mark.asyncio
async def test_acquire_returns_session(pool: SessionPool) -> None:
    await pool.warmup()
    session = await pool.acquire(Role.PLANNER, task_id="t1")
    assert session.role == Role.PLANNER
    assert session.task_id == "t1"
    assert session.status == SessionStatus.ACTIVE


@pytest.mark.asyncio
async def test_acquire_creates_new_if_pool_empty(
    pool: SessionPool, mock_client: OpenCodeClient,
) -> None:
    session = await pool.acquire(Role.WORKER)
    assert session.role == Role.WORKER
    mock_client.start_server.assert_called()


@pytest.mark.asyncio
async def test_release_returns_to_pool(pool: SessionPool) -> None:
    await pool.warmup()
    session = await pool.acquire(Role.PLANNER)
    await pool.release(session.id)
    row = await pool._store.fetch_one(
        "SELECT status FROM sessions WHERE id = ?", (session.id,)
    )
    assert row["status"] == SessionStatus.IDLE.value


@pytest.mark.asyncio
async def test_release_preserves_task_attribution(pool: SessionPool) -> None:
    await pool.warmup()
    session = await pool.acquire(Role.MASTER, task_id="task-123")

    await pool.release(session.id)

    row = await pool._store.fetch_one(
        "SELECT task_id FROM sessions WHERE id = ?", (session.id,)
    )
    assert row["task_id"] == "task-123"


@pytest.mark.asyncio
async def test_send_delegates_to_client(
    pool: SessionPool, mock_client: OpenCodeClient,
) -> None:
    await pool.warmup()
    session = await pool.acquire(Role.WORKER)
    result = await pool.send(session.id, "do the thing")
    assert result == "response text"
    mock_client.send.assert_called_once()


@pytest.mark.asyncio
async def test_acquire_emits_session_created_event(pool: SessionPool, bus: EventBus) -> None:
    await pool.acquire(Role.PLANNER, task_id="t1")
    events = await bus.query(types=[EventType.SESSION_CREATED])
    assert len(events) >= 1


@pytest.mark.asyncio
async def test_create_session_calls_client_create(
    pool: SessionPool, mock_client: OpenCodeClient,
) -> None:
    """Pool should create a session on the OpenCode server, not just generate a local ID."""
    await pool.warmup()
    mock_client.create_session.assert_called()
    session = await pool.acquire(Role.WORKER)
    # Session ID should come from the server (matching ^ses pattern), not a random uuid
    assert session.id.startswith("ses"), f"session ID should start with 'ses', got: {session.id}"


@pytest.mark.asyncio
async def test_create_session_failure_stops_server(
    store: Store, bus: EventBus,
) -> None:
    """A server started but never handed a session must not be left running."""
    client = MagicMock(spec=OpenCodeClient)
    client.start_server = AsyncMock(return_value=(4242, 8080))
    client.create_session = AsyncMock(side_effect=RuntimeError("server never answered"))
    client.stop_server = AsyncMock()

    pool = SessionPool(store, bus, client, warmup_count=1)
    await pool.warmup()

    client.stop_server.assert_awaited_once_with(4242)


@pytest.mark.asyncio
async def test_shutdown_stops_all_sessions(
    pool: SessionPool, mock_client: OpenCodeClient,
) -> None:
    await pool.warmup()
    await pool.acquire(Role.PLANNER)
    await pool.shutdown()
    assert mock_client.stop_server.call_count >= 1
