"""Tests verifying OpenCode subprocess cleanup.

Ensures that server processes are always cleaned up — on normal exit,
on crash, on test teardown — and never leak zombie processes.
"""
from __future__ import annotations

import asyncio
import os
import signal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.core.enums import Role, SessionStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.sessions.acp import ACPBackend
from master.sessions.client import OpenCodeClient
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


def make_mock_client(pids: list[int] | None = None) -> OpenCodeClient:
    """Create a mock client that tracks which PIDs were started/stopped."""
    pid_iter = iter(pids or [10001, 10002, 10003, 10004, 10005])
    stopped_pids: list[int] = []
    session_counter = [0]

    client = MagicMock(spec=OpenCodeClient)

    async def fake_start(**kwargs):
        pid = next(pid_iter)
        return (pid, 8080 + pid % 100)

    async def fake_stop(pid):
        stopped_pids.append(pid)

    async def fake_create_session(port, title, *, model=None):
        session_counter[0] += 1
        return f"ses_test_{session_counter[0]}"

    client.start_server = AsyncMock(side_effect=fake_start)
    client.stop_server = AsyncMock(side_effect=fake_stop)
    client.create_session = AsyncMock(side_effect=fake_create_session)
    client.health = AsyncMock(return_value=True)
    client._stopped_pids = stopped_pids
    return client


async def test_shutdown_stops_all_started_servers(store, bus):
    """Every PID started by warmup must be stopped on shutdown."""
    client = make_mock_client([10001, 10002])
    backend = ACPBackend(client)
    pool = SessionPool(store, bus, backend, warmup_count=2)

    await pool.warmup()
    await pool.acquire(Role.WORKER)

    await pool.shutdown()

    assert sorted(client._stopped_pids) == [10001, 10002]


async def test_shutdown_after_partial_warmup_failure(store, bus):
    """If warmup fails mid-way, shutdown must still stop servers that did start."""
    call_count = 0

    async def flaky_start(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count > 1:
            raise RuntimeError("second server failed")
        return (10001, 8080)

    client = MagicMock(spec=OpenCodeClient)
    client.start_server = AsyncMock(side_effect=flaky_start)
    client.create_session = AsyncMock(return_value="ses_test")
    client.stop_server = AsyncMock()
    client.health = AsyncMock(return_value=True)

    backend = ACPBackend(client)
    pool = SessionPool(store, bus, backend, warmup_count=3)
    await pool.warmup()

    await pool.shutdown()

    client.stop_server.assert_called_with(10001)


async def test_pool_cleanup_on_context_manager(store, bus):
    """Pool used as async context manager should shutdown on exit."""
    client = make_mock_client([10001])
    backend = ACPBackend(client)
    pool = SessionPool(store, bus, backend, warmup_count=1)

    async with pool:
        await pool.acquire(Role.WORKER)

    assert 10001 in client._stopped_pids


async def test_pool_cleanup_on_exception(store, bus):
    """Pool should still cleanup if an exception occurs during use."""
    client = make_mock_client([10001])
    backend = ACPBackend(client)
    pool = SessionPool(store, bus, backend, warmup_count=1)

    with pytest.raises(RuntimeError, match="task exploded"):
        async with pool:
            await pool.acquire(Role.WORKER)
            raise RuntimeError("task exploded")

    assert 10001 in client._stopped_pids
