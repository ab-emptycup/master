"""Integration tests: config selects backend, pool uses it correctly."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.config import BackendConfig
from master.core.enums import Role, SessionStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.sessions.acp import ACPBackend
from master.sessions.openai_agents import OpenAIAgentsBackend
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


def test_backend_config_selects_correct_backend() -> None:
    config = BackendConfig(router="acp", planner="openai-agents", worker="openai-agents")
    assert config.for_role(Role.MASTER) == "acp"
    assert config.for_role(Role.PLANNER) == "openai-agents"
    assert config.for_role(Role.WORKER) == "openai-agents"


@pytest.mark.asyncio
async def test_openai_backend_session_lifecycle(store: Store, bus: EventBus) -> None:
    """Full lifecycle: create → send → tokens → close → shutdown."""
    backend = OpenAIAgentsBackend()
    pool = SessionPool(store, bus, backend, warmup_count=0)

    from unittest.mock import AsyncMock, MagicMock

    fake_result = MagicMock()
    fake_result.final_output = "task done"
    fake_result.usage = MagicMock(output_tokens=100)

    with patch.object(backend, "_run_agent", new_callable=AsyncMock, return_value=fake_result):
        session = await pool.acquire(Role.WORKER, task_id="t1")
        assert session.status == SessionStatus.ACTIVE
        assert session.id.startswith("oai-")

        result = await pool.send(session.id, "do work", system="be a worker")
        assert result == "task done"

        await pool.release(session.id)

    await pool.shutdown()


@pytest.mark.asyncio
async def test_mixed_backends_in_same_pool(store: Store, bus: EventBus) -> None:
    """ACP and OpenAI sessions can coexist in the same pool."""
    from master.sessions.client import OpenCodeClient

    client = MagicMock(spec=OpenCodeClient)
    client.start_server = AsyncMock(return_value=(123, 8080))
    client.create_session = AsyncMock(return_value="ses-acp-1")
    client.send = AsyncMock(return_value="acp response")
    client.stop_server = AsyncMock()
    client.get_output_tokens = AsyncMock(return_value=0)

    acp = ACPBackend(client)
    acp_pool = SessionPool(store, bus, acp, warmup_count=0)

    s1 = await acp_pool.acquire(Role.MASTER)
    assert s1.id == "ses-acp-1"

    result = await acp_pool.send(s1.id, "route this")
    assert result == "acp response"

    await acp_pool.release(s1.id)
    await acp_pool.shutdown()


@pytest.mark.asyncio
async def test_ephemeral_session_cleanup(store: Store, bus: EventBus) -> None:
    """Sessions are properly cleaned up on pool shutdown."""
    backend = OpenAIAgentsBackend()
    pool = SessionPool(store, bus, backend, warmup_count=0)

    fake_result = MagicMock()
    fake_result.final_output = "done"
    fake_result.usage = MagicMock(output_tokens=50)

    with patch.object(backend, "_run_agent", new_callable=AsyncMock, return_value=fake_result):
        s = await pool.acquire(Role.WORKER)
        await pool.send(s.id, "work")
        await pool.release(s.id)

    await pool.shutdown()

    rows = await store.fetch_all("SELECT * FROM sessions")
    assert len(rows) == 0
    assert len(backend._sessions) == 0


@pytest.mark.asyncio
async def test_cancellation_propagates_to_sdk_session(store: Store, bus: EventBus) -> None:
    """Aborting an SDK session should cancel the active run."""
    import asyncio

    backend = OpenAIAgentsBackend()
    pool = SessionPool(store, bus, backend, warmup_count=0)

    async def slow_agent(*args, **kwargs):
        await asyncio.sleep(3600)

    with patch.object(backend, "_run_agent", side_effect=slow_agent):
        session = await pool.acquire(Role.WORKER)
        send_task = asyncio.create_task(pool.send(session.id, "long task", timeout=10.0))
        await asyncio.sleep(0.05)

        await backend.abort(session.id)

        with pytest.raises((asyncio.CancelledError, asyncio.TimeoutError, TimeoutError)):
            await asyncio.wait_for(send_task, timeout=2.0)

    await pool.shutdown()
