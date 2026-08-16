from __future__ import annotations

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
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t1", "myapp", "queued", "feature", "add login"),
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
                "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
                ("t1", "myapp", "queued", "feature", "test"),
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
                    "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
                    ("t1", "myapp", "queued", "feature", "test"),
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
