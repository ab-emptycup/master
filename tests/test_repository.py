from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from master.harness.repository import RepositoryCoordinator


@pytest.mark.asyncio
async def test_cancelled_lease_waiter_does_not_release_owner_lock(tmp_path: Path) -> None:
    coordinator = RepositoryCoordinator()
    lock_id = str(tmp_path / "common")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_lease() -> None:
        async with coordinator.lease((lock_id,)):
            entered.set()
            await release.wait()

    async def wait_for_lease() -> None:
        async with coordinator.lease((lock_id,)):
            pass

    owner = asyncio.create_task(hold_lease())
    await entered.wait()
    waiter = asyncio.create_task(wait_for_lease())
    await asyncio.sleep(0)

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert coordinator.local_lock(lock_id).locked()
    release.set()
    await owner
    assert not coordinator.local_lock(lock_id).locked()
