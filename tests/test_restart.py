from __future__ import annotations

import asyncio

import pytest

from master.harness.repository import RepositoryCoordinator


@pytest.mark.asyncio
async def test_repository_coordinator_exposes_lease_checkpoint() -> None:
    coordinator = RepositoryCoordinator()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold() -> None:
        async with coordinator.lease(()) as _:
            entered.set()
            await release.wait()

    lease = asyncio.create_task(hold())
    await entered.wait()
    checkpoint = asyncio.create_task(coordinator.wait_for_checkpoint())
    await asyncio.sleep(0)
    assert coordinator.has_active_leases
    assert not checkpoint.done()

    release.set()
    await lease
    await checkpoint
    assert not coordinator.has_active_leases
