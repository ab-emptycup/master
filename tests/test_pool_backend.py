"""Tests for SessionPool using the AgentBackend interface."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.core.enums import Role, SessionStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.sessions.backend import AgentBackend
from master.sessions.pool import SessionPool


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
def mock_backend() -> AgentBackend:
    backend = MagicMock(spec=AgentBackend)
    _counter = iter(range(1, 100))
    backend.create_session = AsyncMock(side_effect=lambda **kw: f"ses-{next(_counter):03d}")
    backend.send = AsyncMock(return_value="response text")
    backend.abort = AsyncMock()
    backend.close_session = AsyncMock()
    backend.get_output_tokens = AsyncMock(return_value=0)
    backend.shutdown = AsyncMock()
    return backend


@pytest.fixture
def pool(store: Store, bus: EventBus, mock_backend: AgentBackend) -> SessionPool:
    return SessionPool(store, bus, mock_backend, warmup_count=2)


@pytest.mark.asyncio
async def test_pool_accepts_agent_backend(pool: SessionPool) -> None:
    """SessionPool can be constructed with an AgentBackend."""
    assert pool is not None


@pytest.mark.asyncio
async def test_warmup_creates_sessions_via_backend(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    await pool.warmup()
    assert mock_backend.create_session.call_count == 2


@pytest.mark.asyncio
async def test_acquire_returns_session_via_backend(pool: SessionPool) -> None:
    await pool.warmup()
    session = await pool.acquire(Role.PLANNER, task_id="t1")
    assert session.role == Role.PLANNER
    assert session.task_id == "t1"
    assert session.status == SessionStatus.ACTIVE


@pytest.mark.asyncio
async def test_send_delegates_to_backend(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    await pool.warmup()
    session = await pool.acquire(Role.WORKER)
    result = await pool.send(session.id, "do the thing")
    assert result == "response text"
    mock_backend.send.assert_called_once()


@pytest.mark.asyncio
async def test_shutdown_delegates_to_backend(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    await pool.warmup()
    await pool.acquire(Role.PLANNER)
    await pool.shutdown()
    mock_backend.close_session.assert_called()


@pytest.mark.asyncio
async def test_acquire_creates_session_with_permission_and_cwd(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    """New sessions pass cwd and role-specific permission to the backend."""
    await pool.acquire(Role.WORKER, cwd=Path("/work"))
    create_kwargs = mock_backend.create_session.call_args.kwargs
    assert create_kwargs["permission"] == "allow"
    assert create_kwargs["cwd"] == Path("/work")


@pytest.mark.asyncio
async def test_reap_idle_closes_via_backend(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    await pool.warmup()
    # Force sessions to look very old
    await pool._store.execute(
        "UPDATE sessions SET updated_at = '2000-01-01T00:00:00'"
    )
    reaped = await pool.reap_idle(timeout=1.0)
    assert reaped == 2
    assert mock_backend.close_session.call_count == 2
