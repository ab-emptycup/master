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


_EAGLE_TABLES = {
    "page_mappings",
    "task_inputs",
    "eagle_submissions",
    "eagle_captures",
    "task_actions",
    "task_input_action_links",
}


@pytest.mark.asyncio
async def test_fresh_database_has_eagle_tables_at_current_version(store: Store) -> None:
    async with store:
        await initialize(store)
        tables = await store.fetch_all(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        names = {row["name"] for row in tables}
        assert names >= _EAGLE_TABLES
        columns = await store.fetch_all("PRAGMA table_info(tasks)")
        column_names = {row["name"] for row in columns}
        assert "planner_claim_id" in column_names
        assert "planner_claimed_at" in column_names
        from master.db.schema import check_version

        assert await check_version(store) == SCHEMA_VERSION


async def _create_v5_database(store: Store) -> None:
    """Recreate a v5-era database: base tables minus Eagle additions, stamped v5."""
    v5_tables = """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        type TEXT NOT NULL,
        task_id TEXT,
        worker_id TEXT,
        project TEXT,
        data TEXT
    );
    CREATE TABLE tasks (
        id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        kind TEXT NOT NULL DEFAULT 'feature',
        summary TEXT NOT NULL DEFAULT '',
        output_tokens INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        scope TEXT NOT NULL DEFAULT '',
        planner_session TEXT,
        worktree_path TEXT,
        target_ref TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
    );
    CREATE TABLE workers (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        status TEXT NOT NULL DEFAULT 'starting',
        brief_summary TEXT NOT NULL DEFAULT '',
        session_id TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
    );
    CREATE TABLE sessions (
        id TEXT PRIMARY KEY,
        role TEXT NOT NULL,
        pid INTEGER,
        port INTEGER,
        status TEXT NOT NULL DEFAULT 'warming',
        task_id TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
    );
    CREATE TABLE inbox (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        questions TEXT NOT NULL DEFAULT '[]',
        answers TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        context TEXT NOT NULL DEFAULT '',
        source_type TEXT NOT NULL DEFAULT 'task',
        session_id TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
    );
    CREATE TABLE brainstorm_sessions (
        id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        topic TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'researching',
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
    );
    CREATE TABLE brainstorm_rounds (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES brainstorm_sessions(id),
        round_number INTEGER NOT NULL,
        context TEXT NOT NULL DEFAULT '',
        questions TEXT NOT NULL DEFAULT '[]',
        answers TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        answered_at TEXT
    );
    CREATE TABLE review_cards (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES brainstorm_sessions(id),
        section_title TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL DEFAULT '',
        feedback TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
        updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
    );
    CREATE TABLE experiences (
        id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        role TEXT NOT NULL,
        category TEXT NOT NULL,
        content TEXT NOT NULL,
        source_task_id TEXT,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
    );
    CREATE TABLE learnings (
        id TEXT PRIMARY KEY,
        project TEXT,
        role TEXT,
        content TEXT NOT NULL,
        confirmed INTEGER NOT NULL DEFAULT 0,
        source_experience_ids TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
    );
    CREATE TABLE schema_version (
        version INTEGER NOT NULL
    );
    """
    for statement in v5_tables.strip().split(";"):
        statement = statement.strip()
        if statement:
            await store.execute(statement)
    await store.execute("INSERT INTO schema_version (version) VALUES (5)")


@pytest.mark.asyncio
async def test_v5_database_migrates_to_current_version(store: Store) -> None:
    async with store:
        await _create_v5_database(store)
        await initialize(store)

        tables = await store.fetch_all(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        names = {row["name"] for row in tables}
        assert names >= _EAGLE_TABLES

        columns = await store.fetch_all("PRAGMA table_info(tasks)")
        column_names = {row["name"] for row in columns}
        assert "planner_claim_id" in column_names
        assert "planner_claimed_at" in column_names

        from master.db.schema import check_version

        assert await check_version(store) == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_database_newer_than_executable_rejected(store: Store) -> None:
    async with store:
        await initialize(store)
        await store.execute(
            "UPDATE schema_version SET version = ?", (SCHEMA_VERSION + 1,)
        )
        with pytest.raises(RuntimeError, match="newer than executable version"):
            await initialize(store)


@pytest.mark.asyncio
async def test_initialize_idempotent(store: Store) -> None:
    async with store:
        await initialize(store)
        await initialize(store)
        from master.db.schema import check_version

        assert await check_version(store) == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_v5_to_current_migration_idempotent(store: Store) -> None:
    async with store:
        await _create_v5_database(store)
        await initialize(store)
        await initialize(store)
        from master.db.schema import check_version

        assert await check_version(store) == SCHEMA_VERSION


@pytest.mark.asyncio
async def test_migration_to_v8_adds_owner_client_id(store: Store) -> None:
    async with store:
        await initialize(store)
        rows = await store.fetch_all("PRAGMA table_info(tasks)")
        columns = {row["name"] for row in rows}
        assert "owner_client_id" in columns
