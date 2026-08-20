from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from master.db.store import Store
from master.db.schema import initialize, SCHEMA_VERSION


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "master.db"


@pytest.fixture
def store(db_path: Path) -> Store:
    return Store(db_path)


@pytest.mark.asyncio
async def test_store_creates_database_file(store: Store, db_path: Path) -> None:
    async with store:
        assert db_path.exists()


@pytest.mark.asyncio
async def test_initialize_creates_all_tables(store: Store) -> None:
    async with store:
        await initialize(store)
        tables = await store.fetch_all(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        names = {row["name"] for row in tables}
        assert names >= {"events", "tasks", "workers", "sessions", "inbox", "experiences", "learnings"}


@pytest.mark.asyncio
async def test_store_execute_and_fetch(store: Store) -> None:
    async with store:
        await initialize(store)
        await store.execute(
            "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
            ("t1", "myapp", "queued", "add login")
        )
        row = await store.fetch_one("SELECT * FROM tasks WHERE id = ?", ("t1",))
        assert row is not None
        assert row["project"] == "myapp"
        assert row["status"] == "queued"


@pytest.mark.asyncio
async def test_store_fetch_val(store: Store) -> None:
    async with store:
        await initialize(store)
        count = await store.fetch_val("SELECT COUNT(*) FROM tasks")
        assert count == 0


@pytest.mark.asyncio
async def test_transaction_commits_on_success(store: Store) -> None:
    async with store:
        await initialize(store)
        async with store.transaction():
            await store.execute(
                "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
                ("t1", "myapp", "queued", "test")
            )
        count = await store.fetch_val("SELECT COUNT(*) FROM tasks")
        assert count == 1


@pytest.mark.asyncio
async def test_transaction_rolls_back_on_error(store: Store) -> None:
    async with store:
        await initialize(store)
        with pytest.raises(ValueError):
            async with store.transaction():
                await store.execute(
                    "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
                    ("t1", "myapp", "queued", "test")
                )
                raise ValueError("boom")
        count = await store.fetch_val("SELECT COUNT(*) FROM tasks")
        assert count == 0


@pytest.mark.asyncio
async def test_schema_version_tracked(store: Store) -> None:
    async with store:
        await initialize(store)
        from master.db.schema import check_version
        version = await check_version(store)
        assert version == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_db_property_removed(store: Store) -> None:
    async with store:
        with pytest.raises(AttributeError):
            store.db


@pytest.mark.asyncio
async def test_commit_outside_transaction(store: Store) -> None:
    async with store:
        await initialize(store)
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t1", "myapp", "queued", "feature", "test"),
        )
        await store.commit()
        count = await store.fetch_val("SELECT COUNT(*) FROM tasks")
        assert count == 1


@pytest.mark.asyncio
async def test_commit_inside_transaction_raises(store: Store) -> None:
    async with store:
        await initialize(store)
        with pytest.raises(RuntimeError):
            async with store.transaction():
                await store.commit()


@pytest.mark.asyncio
async def test_nested_transaction_rejected(store: Store) -> None:
    async with store:
        await initialize(store)
        with pytest.raises(RuntimeError, match="nested transactions not supported"):
            async with store.transaction():
                async with store.transaction():
                    pass


@pytest.mark.asyncio
async def test_owner_reentrancy_no_deadlock(store: Store) -> None:
    async with store:
        await initialize(store)
        async with store.transaction():
            await store.execute(
                "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
                ("t1", "myapp", "queued", "feature", "a"),
            )
            row = await store.fetch_one("SELECT * FROM tasks WHERE id = ?", ("t1",))
            assert row is not None
            await store.execute(
                "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
                ("t2", "myapp", "queued", "feature", "b"),
            )
        count = await store.fetch_val("SELECT COUNT(*) FROM tasks")
        assert count == 2


@pytest.mark.asyncio
async def test_concurrent_transaction_exclusion(store: Store) -> None:
    async with store:
        await initialize(store)
        order: list[str] = []
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def first() -> None:
            async with store.transaction():
                order.append("first-start")
                first_entered.set()
                await release_first.wait()
                await store.execute(
                    "INSERT INTO tasks (id, project, status, kind, summary) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("t1", "myapp", "queued", "feature", "first"),
                )
                order.append("first-end")

        async def second() -> None:
            await first_entered.wait()
            async with store.transaction():
                order.append("second-start")
                await store.execute(
                    "INSERT INTO tasks (id, project, status, kind, summary) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("t2", "myapp", "queued", "feature", "second"),
                )
                order.append("second-end")

        task_first = asyncio.ensure_future(first())
        task_second = asyncio.ensure_future(second())
        await first_entered.wait()
        # second must be blocked waiting for the lock while first holds it
        await asyncio.sleep(0.05)
        assert order == ["first-start"]
        release_first.set()
        await asyncio.gather(task_first, task_second)

        assert order == ["first-start", "first-end", "second-start", "second-end"]
        count = await store.fetch_val("SELECT COUNT(*) FROM tasks")
        assert count == 2


@pytest.mark.asyncio
async def test_cancellation_rolls_back_transaction(store: Store) -> None:
    async with store:
        await initialize(store)
        started = asyncio.Event()

        async def doomed() -> None:
            async with store.transaction():
                await store.execute(
                    "INSERT INTO tasks (id, project, status, kind, summary) "
                    "VALUES (?, ?, ?, ?, ?)",
                    ("t1", "myapp", "queued", "feature", "test"),
                )
                started.set()
                await asyncio.sleep(10)

        task = asyncio.ensure_future(doomed())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        count = await store.fetch_val("SELECT COUNT(*) FROM tasks")
        assert count == 0
        # store must be usable after the cancelled transaction rolled back
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t2", "myapp", "queued", "feature", "after"),
        )
        count = await store.fetch_val("SELECT COUNT(*) FROM tasks")
        assert count == 1
