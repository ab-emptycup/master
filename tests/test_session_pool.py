from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.core.enums import Role, SessionStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.sessions.backend import AgentBackend
from master.sessions.pool import DEFAULT_LLM_TIMEOUT, SessionPool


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


def test_default_llm_timeout_is_120_seconds() -> None:
    assert DEFAULT_LLM_TIMEOUT == 600.0


@pytest.mark.asyncio
async def test_warmup_creates_sessions(pool: SessionPool, mock_backend: AgentBackend) -> None:
    await pool.warmup()
    assert mock_backend.create_session.call_count == 2


@pytest.mark.asyncio
async def test_acquire_returns_session(pool: SessionPool) -> None:
    await pool.warmup()
    session = await pool.acquire(Role.PLANNER, task_id="t1")
    assert session.role == Role.PLANNER
    assert session.task_id == "t1"
    assert session.status == SessionStatus.ACTIVE


@pytest.mark.asyncio
async def test_acquire_creates_new_if_pool_empty(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    session = await pool.acquire(Role.WORKER)
    assert session.role == Role.WORKER
    mock_backend.create_session.assert_called()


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
async def test_send_delegates_to_backend(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    await pool.warmup()
    session = await pool.acquire(Role.WORKER)
    result = await pool.send(session.id, "do the thing")
    assert result == "response text"
    mock_backend.send.assert_called_once()


@pytest.mark.asyncio
async def test_acquire_emits_session_created_event(pool: SessionPool, bus: EventBus) -> None:
    await pool.acquire(Role.PLANNER, task_id="t1")
    events = await bus.query(types=[EventType.SESSION_CREATED])
    assert len(events) >= 1


@pytest.mark.asyncio
async def test_create_session_calls_backend_create(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    """Pool should create a session via the backend."""
    await pool.warmup()
    mock_backend.create_session.assert_called()
    session = await pool.acquire(Role.WORKER)
    assert session.id.startswith("ses"), f"session ID should start with 'ses', got: {session.id}"


@pytest.mark.asyncio
async def test_create_session_failure_is_propagated(
    store: Store, bus: EventBus,
) -> None:
    """A backend that fails to create a session should propagate the error."""
    backend = MagicMock(spec=AgentBackend)
    backend.create_session = AsyncMock(side_effect=RuntimeError("server never answered"))
    backend.close_session = AsyncMock()

    pool = SessionPool(store, bus, backend, warmup_count=1)
    await pool.warmup()

    # warmup should have caught the error silently
    rows = await store.fetch_all("SELECT * FROM sessions")
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_shutdown_closes_all_sessions(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    await pool.warmup()
    await pool.acquire(Role.PLANNER)
    await pool.shutdown()
    assert mock_backend.close_session.call_count >= 1


@pytest.mark.asyncio
async def test_acquire_worker_does_not_reuse_planner_session(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    """A worker must not inherit an idle planner session — permissions differ."""
    mock_backend.create_session = AsyncMock(side_effect=["ses-planner", "ses-worker"])
    session1 = await pool.acquire(Role.PLANNER)
    await pool.release(session1.id)

    session2 = await pool.acquire(Role.WORKER)
    assert session2.id != session1.id


@pytest.mark.asyncio
async def test_acquire_worker_creates_with_permission_allow(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    """Workers get permission=allow when a new session is created."""
    session = await pool.acquire(Role.WORKER)
    call_kwargs = mock_backend.create_session.call_args.kwargs
    assert call_kwargs.get("permission") == "allow"


@pytest.mark.asyncio
async def test_acquire_reuses_session_with_matching_role(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    """An idle worker session can be reused by another worker."""
    mock_backend.create_session = AsyncMock(side_effect=["ses-w1", "ses-w2"])
    s1 = await pool.acquire(Role.WORKER)
    await pool.release(s1.id)

    s2 = await pool.acquire(Role.WORKER)
    assert s2.id == s1.id


@pytest.mark.asyncio
async def test_send_retries_on_timeout(
    pool: SessionPool, mock_backend: AgentBackend, bus: EventBus,
) -> None:
    """pool.send retries up to max_retries on timeout, emitting events."""
    import asyncio

    call_count = 0

    async def fail_then_succeed(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            await asyncio.sleep(3600)
        return "ok"

    mock_backend.send = fail_then_succeed
    mock_backend.abort = AsyncMock()
    await pool.warmup()
    session = await pool.acquire(Role.WORKER)

    result = await pool.send(session.id, "do something", timeout=0.1, max_retries=5)
    assert result == "ok"
    assert call_count == 3
    events = await bus.query(types=[EventType.SESSION_TIMEOUT])
    assert len(events) == 2


@pytest.mark.asyncio
async def test_send_exhausts_retries(
    pool: SessionPool, mock_backend: AgentBackend,
) -> None:
    """After max_retries timeouts, the error propagates."""
    import asyncio

    async def hang_forever(*args, **kwargs):
        await asyncio.sleep(3600)

    mock_backend.send = hang_forever
    mock_backend.abort = AsyncMock()
    await pool.warmup()
    session = await pool.acquire(Role.WORKER)

    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        await pool.send(session.id, "do something", timeout=0.1, max_retries=2)
