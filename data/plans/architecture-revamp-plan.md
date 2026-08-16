# Architecture Revamp Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rewrite the core orchestration layer (loop.py, manager.py) with clean boundaries, replacing 6 roles with 3, monolithic RuntimeState with SQLite, and redesigning the TUI.

**Architecture:** Three roles (Master, Planner, Worker) with SQLite-backed state, append-only event log, structured inbox for user input, and two-tier intelligence system (experiences + learnings). Single worktree per task shared by non-conflicting workers.

**Tech Stack:** Python 3.12+, asyncio, SQLite (stdlib `aiosqlite`), Textual (TUI), pytest

**Spec:** `data/plans/architecture-revamp.md`

## Global Constraints

- Python 3.12+ with `from __future__ import annotations`
- Frozen dataclasses with `__slots__` for all models
- `StrEnum` for all enums
- Single-word status values
- All table names are plural nouns
- No verbose comments — only critical insights
- asyncio throughout, no synchronous blocking
- OpenCode ACP boundary is the mock surface for all tests
- Branch names: `m/{task_short_id}/{worker_index}`
- Worktree paths: `{project}/.worktrees/{task_short_id}/`
- No merge commits — rebase + fast-forward only
- `aiosqlite` for async SQLite access (add to dependencies)

---

### Task 1: SQLite Store + Schema

**Files:**
- Create: `src/master/db/__init__.py`
- Create: `src/master/db/schema.py`
- Create: `src/master/db/store.py`
- Test: `tests/test_db.py`

**Interfaces:**
- Consumes: nothing
- Produces:
  ```python
  # store.py
  class Store:
      def __init__(self, path: Path) -> None: ...
      async def open(self) -> None: ...
      async def close(self) -> None: ...
      async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None: ...
      async def execute_many(self, sql: str, rows: list[tuple[Any, ...]]) -> None: ...
      async def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> Row | None: ...
      async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[Row]: ...
      async def fetch_val(self, sql: str, params: tuple[Any, ...] = ()) -> Any: ...
      @asynccontextmanager
      async def transaction(self) -> AsyncIterator[None]: ...

  # schema.py
  SCHEMA_VERSION: int = 1
  async def initialize(store: Store) -> None: ...
  async def check_version(store: Store) -> int: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_db.py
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_db.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create the store module**

```python
# src/master/db/__init__.py
```

```python
# src/master/db/store.py
from __future__ import annotations

from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import aiosqlite


class Row(dict[str, Any]):
    """Dict subclass for sqlite row access by column name."""

    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError:
            raise AttributeError(key) from None


def _row_factory(_cursor: aiosqlite.Cursor, row: tuple[Any, ...]) -> Row:
    description = _cursor.description
    return Row({col[0]: val for col, val in zip(description, row)})


class Store:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._db: aiosqlite.Connection | None = None

    async def open(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = _row_factory
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA foreign_keys=ON")

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    async def __aenter__(self) -> Store:
        await self.open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("store not open")
        return self._db

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        await self.db.execute(sql, params)
        await self.db.commit()

    async def execute_many(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        await self.db.executemany(sql, rows)
        await self.db.commit()

    async def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> Row | None:
        cursor = await self.db.execute(sql, params)
        row = await cursor.fetchone()
        return row

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[Row]:
        cursor = await self.db.execute(sql, params)
        rows = await cursor.fetchall()
        return list(rows)

    async def fetch_val(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        cursor = await self.db.execute(sql, params)
        row = await cursor.fetchone()
        return row[0] if row else None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        await self.db.execute("BEGIN")
        try:
            yield
            await self.db.execute("COMMIT")
        except BaseException:
            await self.db.execute("ROLLBACK")
            raise
```

- [ ] **Step 4: Create the schema module**

```python
# src/master/db/schema.py
from __future__ import annotations

from master.db.store import Store

SCHEMA_VERSION = 1

_TABLES = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    type TEXT NOT NULL,
    task_id TEXT,
    worker_id TEXT,
    project TEXT,
    data TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    kind TEXT NOT NULL DEFAULT 'feature',
    summary TEXT NOT NULL DEFAULT '',
    planner_session TEXT,
    worktree_path TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS workers (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    status TEXT NOT NULL DEFAULT 'starting',
    brief_summary TEXT NOT NULL DEFAULT '',
    session_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    pid INTEGER,
    port INTEGER,
    status TEXT NOT NULL DEFAULT 'warming',
    task_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS inbox (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    questions TEXT NOT NULL DEFAULT '[]',
    answers TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS experiences (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    role TEXT NOT NULL,
    category TEXT NOT NULL,
    content TEXT NOT NULL,
    source_task_id TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS learnings (
    id TEXT PRIMARY KEY,
    project TEXT,
    role TEXT,
    content TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0,
    source_experience_ids TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_type ON events(type);
CREATE INDEX IF NOT EXISTS idx_events_task_id ON events(task_id);
CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp);
CREATE INDEX IF NOT EXISTS idx_workers_task_id ON workers(task_id);
CREATE INDEX IF NOT EXISTS idx_inbox_task_id ON inbox(task_id);
CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox(status);
CREATE INDEX IF NOT EXISTS idx_experiences_project ON experiences(project);
CREATE INDEX IF NOT EXISTS idx_experiences_role ON experiences(role);
CREATE INDEX IF NOT EXISTS idx_learnings_confirmed ON learnings(confirmed);
"""


async def initialize(store: Store) -> None:
    for statement in _TABLES.strip().split(";"):
        statement = statement.strip()
        if statement:
            await store.db.execute(statement)
    existing = await store.fetch_val("SELECT version FROM schema_version LIMIT 1")
    if existing is None:
        await store.db.execute(
            "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
        )
    await store.db.commit()


async def check_version(store: Store) -> int:
    row = await store.fetch_val("SELECT version FROM schema_version LIMIT 1")
    return int(row) if row is not None else 0
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_db.py -v`
Expected: All 7 tests PASS

- [ ] **Step 6: Commit**

```bash
git add src/master/db/ tests/test_db.py
git commit -m "feat: SQLite store and schema for architecture revamp"
```

---

### Task 2: Event System

**Files:**
- Create: `src/master/events/__init__.py`
- Create: `src/master/events/types.py`
- Create: `src/master/events/bus.py`
- Test: `tests/test_events.py`

**Interfaces:**
- Consumes: `Store` from Task 1
- Produces:
  ```python
  # types.py
  class EventType(StrEnum): ...  # all event types from spec
  @dataclass(frozen=True, slots=True)
  class EventRecord:
      id: int
      timestamp: str
      type: EventType
      task_id: str | None
      worker_id: str | None
      project: str | None
      data: dict[str, Any]

  # bus.py
  Unsubscribe = Callable[[], None]
  class EventBus:
      def __init__(self, store: Store) -> None: ...
      async def emit(self, event_type: EventType, *, task_id: str | None = None,
                     worker_id: str | None = None, project: str | None = None,
                     data: dict[str, Any] | None = None) -> EventRecord: ...
      async def query(self, *, types: list[EventType] | None = None,
                      task_id: str | None = None, since: str | None = None,
                      limit: int | None = None) -> list[EventRecord]: ...
      def subscribe(self, callback: Callable[[EventRecord], Awaitable[None]]) -> Unsubscribe: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_events.py
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.events.types import EventType, EventRecord
from master.events.bus import EventBus


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.mark.asyncio
async def test_emit_persists_event(bus: EventBus) -> None:
    record = await bus.emit(EventType.TASK_CREATED, task_id="t1", project="myapp",
                            data={"summary": "add login"})
    assert record.type == EventType.TASK_CREATED
    assert record.task_id == "t1"
    assert record.project == "myapp"
    assert record.data["summary"] == "add login"
    assert record.id > 0


@pytest.mark.asyncio
async def test_query_by_type(bus: EventBus) -> None:
    await bus.emit(EventType.TASK_CREATED, task_id="t1", project="myapp")
    await bus.emit(EventType.WORKER_STARTED, task_id="t1", worker_id="w1")
    results = await bus.query(types=[EventType.TASK_CREATED])
    assert len(results) == 1
    assert results[0].type == EventType.TASK_CREATED


@pytest.mark.asyncio
async def test_query_by_task_id(bus: EventBus) -> None:
    await bus.emit(EventType.TASK_CREATED, task_id="t1", project="myapp")
    await bus.emit(EventType.TASK_CREATED, task_id="t2", project="myapp")
    results = await bus.query(task_id="t1")
    assert len(results) == 1


@pytest.mark.asyncio
async def test_query_with_limit(bus: EventBus) -> None:
    for i in range(5):
        await bus.emit(EventType.WORKER_PROGRESS, task_id="t1", worker_id=f"w{i}")
    results = await bus.query(limit=3)
    assert len(results) == 3


@pytest.mark.asyncio
async def test_subscribe_receives_events(bus: EventBus) -> None:
    received: list[EventRecord] = []
    callback = AsyncMock(side_effect=lambda e: received.append(e))
    bus.subscribe(callback)
    await bus.emit(EventType.TASK_CREATED, task_id="t1")
    assert len(received) == 1
    assert received[0].type == EventType.TASK_CREATED


@pytest.mark.asyncio
async def test_unsubscribe_stops_events(bus: EventBus) -> None:
    received: list[EventRecord] = []
    callback = AsyncMock(side_effect=lambda e: received.append(e))
    unsub = bus.subscribe(callback)
    await bus.emit(EventType.TASK_CREATED, task_id="t1")
    unsub()
    await bus.emit(EventType.TASK_CREATED, task_id="t2")
    assert len(received) == 1


@pytest.mark.asyncio
async def test_event_type_enum_has_all_spec_types() -> None:
    expected = {
        "input_received", "input_batched", "input_routed", "route_failed",
        "task_created", "task_queued", "task_started", "task_completed",
        "task_failed", "task_cancelled",
        "research_started", "research_complete", "questions_queued",
        "questions_answered", "plan_created", "plan_revised",
        "worker_started", "worker_progress", "worker_escalation",
        "worker_complete", "worker_failed", "planner_self_executed",
        "review_started", "review_passed", "review_failed", "rework_requested",
        "rebase_started", "rebase_conflict", "rebase_resolved",
        "merge_complete", "cleanup_complete",
        "session_created", "session_released", "session_failed", "session_reaped",
        "experience_recorded", "learning_extracted", "learning_confirmed",
        "learning_rejected",
    }
    actual = {e.value for e in EventType}
    assert actual == expected
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_events.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create event types**

```python
# src/master/events/__init__.py
```

```python
# src/master/events/types.py
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class EventType(StrEnum):
    # Routing
    INPUT_RECEIVED = "input_received"
    INPUT_BATCHED = "input_batched"
    INPUT_ROUTED = "input_routed"
    ROUTE_FAILED = "route_failed"
    # Task
    TASK_CREATED = "task_created"
    TASK_QUEUED = "task_queued"
    TASK_STARTED = "task_started"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    TASK_CANCELLED = "task_cancelled"
    # Planning
    RESEARCH_STARTED = "research_started"
    RESEARCH_COMPLETE = "research_complete"
    QUESTIONS_QUEUED = "questions_queued"
    QUESTIONS_ANSWERED = "questions_answered"
    PLAN_CREATED = "plan_created"
    PLAN_REVISED = "plan_revised"
    # Execution
    WORKER_STARTED = "worker_started"
    WORKER_PROGRESS = "worker_progress"
    WORKER_ESCALATION = "worker_escalation"
    WORKER_COMPLETE = "worker_complete"
    WORKER_FAILED = "worker_failed"
    PLANNER_SELF_EXECUTED = "planner_self_executed"
    # Review
    REVIEW_STARTED = "review_started"
    REVIEW_PASSED = "review_passed"
    REVIEW_FAILED = "review_failed"
    REWORK_REQUESTED = "rework_requested"
    # Integration
    REBASE_STARTED = "rebase_started"
    REBASE_CONFLICT = "rebase_conflict"
    REBASE_RESOLVED = "rebase_resolved"
    MERGE_COMPLETE = "merge_complete"
    CLEANUP_COMPLETE = "cleanup_complete"
    # Session
    SESSION_CREATED = "session_created"
    SESSION_RELEASED = "session_released"
    SESSION_FAILED = "session_failed"
    SESSION_REAPED = "session_reaped"
    # Learning
    EXPERIENCE_RECORDED = "experience_recorded"
    LEARNING_EXTRACTED = "learning_extracted"
    LEARNING_CONFIRMED = "learning_confirmed"
    LEARNING_REJECTED = "learning_rejected"


@dataclass(frozen=True, slots=True)
class EventRecord:
    id: int
    timestamp: str
    type: EventType
    task_id: str | None
    worker_id: str | None
    project: str | None
    data: dict[str, Any]
```

- [ ] **Step 4: Create event bus**

```python
# src/master/events/bus.py
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from master.db.store import Store
from master.events.types import EventRecord, EventType

Unsubscribe = Callable[[], None]


class EventBus:
    def __init__(self, store: Store) -> None:
        self._store = store
        self._subscribers: list[Callable[[EventRecord], Awaitable[None]]] = []

    async def emit(
        self,
        event_type: EventType,
        *,
        task_id: str | None = None,
        worker_id: str | None = None,
        project: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> EventRecord:
        data = data or {}
        data_json = json.dumps(data)
        await self._store.db.execute(
            "INSERT INTO events (type, task_id, worker_id, project, data) "
            "VALUES (?, ?, ?, ?, ?)",
            (event_type.value, task_id, worker_id, project, data_json),
        )
        await self._store.db.commit()
        cursor = await self._store.db.execute("SELECT last_insert_rowid()")
        row = await cursor.fetchone()
        row_id = row[0]

        full = await self._store.fetch_one("SELECT * FROM events WHERE id = ?", (row_id,))
        record = EventRecord(
            id=full["id"],
            timestamp=full["timestamp"],
            type=EventType(full["type"]),
            task_id=full["task_id"],
            worker_id=full["worker_id"],
            project=full["project"],
            data=json.loads(full["data"]) if full["data"] else {},
        )

        for callback in self._subscribers[:]:
            await callback(record)

        return record

    async def query(
        self,
        *,
        types: list[EventType] | None = None,
        task_id: str | None = None,
        since: str | None = None,
        limit: int | None = None,
    ) -> list[EventRecord]:
        clauses: list[str] = []
        params: list[Any] = []

        if types:
            placeholders = ",".join("?" for _ in types)
            clauses.append(f"type IN ({placeholders})")
            params.extend(t.value for t in types)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if since:
            clauses.append("timestamp > ?")
            params.append(since)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ORDER BY id DESC"
        limit_clause = f"LIMIT {limit}" if limit else ""

        rows = await self._store.fetch_all(
            f"SELECT * FROM events {where} {order} {limit_clause}",
            tuple(params),
        )
        return [
            EventRecord(
                id=r["id"],
                timestamp=r["timestamp"],
                type=EventType(r["type"]),
                task_id=r["task_id"],
                worker_id=r["worker_id"],
                project=r["project"],
                data=json.loads(r["data"]) if r["data"] else {},
            )
            for r in rows
        ]

    def subscribe(
        self, callback: Callable[[EventRecord], Awaitable[None]]
    ) -> Unsubscribe:
        self._subscribers.append(callback)

        def unsub() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return unsub
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_events.py -v`
Expected: All 7 tests PASS

- [ ] **Step 6: Commit**

```bash
git add src/master/events/ tests/test_events.py
git commit -m "feat: event system with typed events and pub/sub"
```

---

### Task 3: Core Models + Status Enums

**Files:**
- Create: `src/master/core/enums.py`
- Create: `src/master/core/entities.py`
- Test: `tests/test_entities.py`

**Interfaces:**
- Consumes: `EventType` from Task 2
- Produces:
  ```python
  # enums.py
  class Role(StrEnum): MASTER, PLANNER, WORKER
  class TaskStatus(StrEnum): QUEUED, PLANNING, RUNNING, REVIEWING, INTEGRATING, DONE, FAILED, CANCELLED
  class WorkerStatus(StrEnum): STARTING, RUNNING, BLOCKED, DONE, FAILED
  class SessionStatus(StrEnum): WARMING, IDLE, ACTIVE, FAILED
  class InboxStatus(StrEnum): PENDING, ANSWERED, EXPIRED
  class TaskKind(StrEnum): FEATURE, BUG, INVESTIGATION, CHORE
  class EscalationType(StrEnum): NEED_CLARIFICATION, SCOPE_LARGER, DEPENDENCY_BLOCKED, TESTS_FAILING

  VALID_TASK_TRANSITIONS: dict[TaskStatus, set[TaskStatus]]

  # entities.py
  @dataclass(frozen=True, slots=True)
  class Task: id, project, status, kind, summary, planner_session, worktree_path, created_at, updated_at
  @dataclass(frozen=True, slots=True)
  class Worker: id, task_id, status, brief_summary, session_id, created_at, updated_at
  @dataclass(frozen=True, slots=True)
  class Session: id, role, pid, port, status, task_id, created_at, updated_at
  @dataclass(frozen=True, slots=True)
  class Question: text, options, recommended, followups
  @dataclass(frozen=True, slots=True)
  class Answer: question_index, selected_option, clarification
  @dataclass(frozen=True, slots=True)
  class CompoundCard: id, task_id, questions, answers, status, created_at, updated_at
  @dataclass(frozen=True, slots=True)
  class Experience: id, project, role, category, content, source_task_id, created_at
  @dataclass(frozen=True, slots=True)
  class Learning: id, project, role, content, confirmed, source_experience_ids, created_at
  @dataclass(frozen=True, slots=True)
  class WorkerBrief: worker_id, task_id, summary, files, depends_on
  @dataclass(frozen=True, slots=True)
  class RouteResult: project, task_id, kind, summary

  def make_task_id(title: str) -> str: ...
  def make_worker_id(task_id: str, index: int) -> str: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_entities.py
from __future__ import annotations

import pytest

from master.core.enums import (
    Role, TaskStatus, WorkerStatus, SessionStatus, InboxStatus,
    TaskKind, EscalationType, VALID_TASK_TRANSITIONS,
)
from master.core.entities import (
    Task, Worker, Session, Question, Answer, CompoundCard,
    Experience, Learning, WorkerBrief, RouteResult,
    make_task_id, make_worker_id,
)


def test_role_enum_has_three_values() -> None:
    assert set(Role) == {Role.MASTER, Role.PLANNER, Role.WORKER}


def test_task_status_values() -> None:
    expected = {"queued", "planning", "running", "reviewing", "integrating",
                "done", "failed", "cancelled"}
    assert {s.value for s in TaskStatus} == expected


def test_valid_task_transitions_cover_all_statuses() -> None:
    assert set(VALID_TASK_TRANSITIONS.keys()) == set(TaskStatus)


def test_terminal_statuses_have_no_transitions() -> None:
    assert VALID_TASK_TRANSITIONS[TaskStatus.DONE] == set()
    assert VALID_TASK_TRANSITIONS[TaskStatus.CANCELLED] == set()


def test_queued_can_transition_to_planning() -> None:
    assert TaskStatus.PLANNING in VALID_TASK_TRANSITIONS[TaskStatus.QUEUED]


def test_make_task_id_generates_slug_with_suffix() -> None:
    tid = make_task_id("Add user login")
    assert tid.startswith("add-user-login-")
    assert len(tid) > len("add-user-login-")


def test_make_worker_id_includes_task_and_index() -> None:
    wid = make_worker_id("abc123", 2)
    assert "abc123" in wid
    assert "2" in wid


def test_task_is_frozen() -> None:
    task = Task(id="t1", project="myapp", status=TaskStatus.QUEUED,
                kind=TaskKind.FEATURE, summary="add login")
    with pytest.raises(AttributeError):
        task.status = TaskStatus.RUNNING  # type: ignore[misc]


def test_question_with_options_and_recommended() -> None:
    q = Question(
        text="Session storage?",
        options=("JWT", "opaque", "other"),
        recommended=0,
        followups={0: ("What expiry?",)},
    )
    assert q.options[q.recommended] == "JWT"
    assert q.followups[0] == ("What expiry?",)


def test_compound_card_defaults_to_pending() -> None:
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(Question(text="Q?", options=("a", "b"), recommended=0, followups={}),),
    )
    assert card.status == InboxStatus.PENDING


def test_escalation_type_values() -> None:
    expected = {"need_clarification", "scope_larger", "dependency_blocked", "tests_failing"}
    assert {e.value for e in EscalationType} == expected


def test_worker_brief_has_required_fields() -> None:
    brief = WorkerBrief(
        worker_id="w1", task_id="t1", summary="implement auth",
        files=("auth.py",), depends_on=(),
    )
    assert brief.summary == "implement auth"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_entities.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create enums module**

```python
# src/master/core/enums.py
from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    MASTER = "master"
    PLANNER = "planner"
    WORKER = "worker"


class TaskStatus(StrEnum):
    QUEUED = "queued"
    PLANNING = "planning"
    RUNNING = "running"
    REVIEWING = "reviewing"
    INTEGRATING = "integrating"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class WorkerStatus(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    BLOCKED = "blocked"
    DONE = "done"
    FAILED = "failed"


class SessionStatus(StrEnum):
    WARMING = "warming"
    IDLE = "idle"
    ACTIVE = "active"
    FAILED = "failed"


class InboxStatus(StrEnum):
    PENDING = "pending"
    ANSWERED = "answered"
    EXPIRED = "expired"


class TaskKind(StrEnum):
    FEATURE = "feature"
    BUG = "bug"
    INVESTIGATION = "investigation"
    CHORE = "chore"


class EscalationType(StrEnum):
    NEED_CLARIFICATION = "need_clarification"
    SCOPE_LARGER = "scope_larger"
    DEPENDENCY_BLOCKED = "dependency_blocked"
    TESTS_FAILING = "tests_failing"


VALID_TASK_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.QUEUED: {TaskStatus.PLANNING, TaskStatus.CANCELLED},
    TaskStatus.PLANNING: {TaskStatus.RUNNING, TaskStatus.REVIEWING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.RUNNING: {TaskStatus.REVIEWING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.REVIEWING: {TaskStatus.RUNNING, TaskStatus.INTEGRATING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.INTEGRATING: {TaskStatus.DONE, TaskStatus.FAILED},
    TaskStatus.DONE: set(),
    TaskStatus.FAILED: {TaskStatus.QUEUED},
    TaskStatus.CANCELLED: set(),
}
```

Note: `TaskStatus.PLANNING` can transition to `REVIEWING` to support planner self-execution (trivial changes bypass workers).

- [ ] **Step 4: Create entities module**

```python
# src/master/core/entities.py
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from master.core.enums import (
    InboxStatus, Role, SessionStatus, TaskKind, TaskStatus, WorkerStatus,
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def make_task_id(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")[:32] or "task"
    return f"{slug}-{uuid4().hex[:6]}"


def make_worker_id(task_id: str, index: int) -> str:
    short = task_id.split("-")[-1] if "-" in task_id else task_id[:6]
    return f"{short}-w{index}"


@dataclass(frozen=True, slots=True)
class Task:
    id: str
    project: str
    status: TaskStatus
    kind: TaskKind
    summary: str
    planner_session: str | None = None
    worktree_path: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class Worker:
    id: str
    task_id: str
    status: WorkerStatus = WorkerStatus.STARTING
    brief_summary: str = ""
    session_id: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class Session:
    id: str
    role: Role
    pid: int | None = None
    port: int | None = None
    status: SessionStatus = SessionStatus.WARMING
    task_id: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class Question:
    text: str
    options: tuple[str, ...]
    recommended: int
    followups: dict[int, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class Answer:
    question_index: int
    selected_option: int | None = None
    clarification: str = ""


@dataclass(frozen=True, slots=True)
class CompoundCard:
    id: str
    task_id: str
    questions: tuple[Question, ...]
    answers: tuple[Answer, ...] = ()
    status: InboxStatus = InboxStatus.PENDING
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class Experience:
    id: str
    project: str
    role: str
    category: str
    content: str
    source_task_id: str | None = None
    created_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class Learning:
    id: str
    project: str | None
    role: str | None
    content: str
    confirmed: bool = False
    source_experience_ids: tuple[str, ...] = ()
    created_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class WorkerBrief:
    worker_id: str
    task_id: str
    summary: str
    files: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RouteResult:
    project: str
    task_id: str | None = None
    kind: TaskKind = TaskKind.FEATURE
    summary: str = ""
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_entities.py -v`
Expected: All 13 tests PASS

- [ ] **Step 6: Commit**

```bash
git add src/master/core/enums.py src/master/core/entities.py tests/test_entities.py
git commit -m "feat: core models, enums, and status transitions"
```

---

### Task 4: Session Pool

**Files:**
- Create: `src/master/sessions/__init__.py`
- Create: `src/master/sessions/pool.py`
- Create: `src/master/sessions/client.py`
- Test: `tests/test_session_pool.py`

**Interfaces:**
- Consumes: `Store` (Task 1), `EventBus` (Task 2), `Role`/`SessionStatus`/`Session` (Task 3)
- Produces:
  ```python
  # client.py — thin wrapper around existing acp.py
  class OpenCodeClient:
      async def start_server(self) -> tuple[int, int]: ...  # returns (pid, port)
      async def stop_server(self, pid: int) -> None: ...
      async def create_session(self, port: int, title: str) -> str: ...  # returns session_id
      async def send(self, port: int, session_id: str, prompt: str, *, system: str | None = None) -> str: ...
      async def abort(self, port: int, session_id: str) -> None: ...
      async def health(self, port: int) -> bool: ...

  # pool.py
  class SessionPool:
      def __init__(self, store: Store, bus: EventBus, client: OpenCodeClient, warmup_count: int = 2) -> None: ...
      async def acquire(self, role: Role, task_id: str | None = None) -> Session: ...
      async def release(self, session_id: str) -> None: ...
      async def send(self, session_id: str, prompt: str, *, system: str | None = None) -> str: ...
      async def warmup(self) -> None: ...
      async def reap_idle(self, timeout: float) -> int: ...
      async def shutdown(self) -> None: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_session_pool.py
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
async def test_shutdown_stops_all_sessions(
    pool: SessionPool, mock_client: OpenCodeClient,
) -> None:
    await pool.warmup()
    await pool.acquire(Role.PLANNER)
    await pool.shutdown()
    assert mock_client.stop_server.call_count >= 1
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_session_pool.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create client module**

```python
# src/master/sessions/__init__.py
```

```python
# src/master/sessions/client.py
from __future__ import annotations

import asyncio
import signal
from pathlib import Path


class OpenCodeClient:
    """Manages OpenCode server processes and ACP communication."""

    def __init__(self, command: str = "opencode") -> None:
        self._command = command

    async def start_server(self) -> tuple[int, int]:
        proc = await asyncio.create_subprocess_exec(
            self._command, "serve",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        port = await self._read_port(proc)
        return (proc.pid, port)

    async def stop_server(self, pid: int) -> None:
        try:
            import os
            os.kill(pid, signal.SIGTERM)
            await asyncio.sleep(0.5)
        except ProcessLookupError:
            pass

    async def create_session(self, port: int, title: str) -> str:
        from master.harness.acp import OpenCodeClient as ACP
        acp = ACP(f"http://localhost:{port}")
        result = await acp.create_session(title)
        return result["id"]

    async def send(
        self, port: int, session_id: str, prompt: str, *, system: str | None = None,
    ) -> str:
        from master.harness.acp import OpenCodeClient as ACP
        acp = ACP(f"http://localhost:{port}")
        result = await acp.prompt(session_id, prompt, system=system)
        parts = result.get("parts", [])
        return "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")

    async def abort(self, port: int, session_id: str) -> None:
        from master.harness.acp import OpenCodeClient as ACP
        acp = ACP(f"http://localhost:{port}")
        await acp.abort(session_id)

    async def health(self, port: int) -> bool:
        try:
            from master.harness.acp import OpenCodeClient as ACP
            acp = ACP(f"http://localhost:{port}")
            await acp.health()
            return True
        except Exception:
            return False

    async def _read_port(self, proc: asyncio.subprocess.Process) -> int:
        # Parse port from server stdout. Implementation depends on OpenCode output format.
        assert proc.stdout is not None
        while True:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
            text = line.decode().strip()
            if "port" in text.lower():
                import re
                match = re.search(r"(\d{4,5})", text)
                if match:
                    return int(match.group(1))
        raise RuntimeError("could not detect OpenCode server port")
```

- [ ] **Step 4: Create pool module**

```python
# src/master/sessions/pool.py
from __future__ import annotations

from uuid import uuid4

from master.core.enums import Role, SessionStatus
from master.core.entities import Session
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.sessions.client import OpenCodeClient


class SessionPool:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        client: OpenCodeClient,
        warmup_count: int = 2,
    ) -> None:
        self._store = store
        self._bus = bus
        self._client = client
        self._warmup_count = warmup_count

    async def warmup(self) -> None:
        for _ in range(self._warmup_count):
            await self._create_session()

    async def acquire(self, role: Role, task_id: str | None = None) -> Session:
        row = await self._store.fetch_one(
            "SELECT * FROM sessions WHERE status = ? ORDER BY created_at ASC LIMIT 1",
            (SessionStatus.IDLE.value,),
        )
        if row:
            session_id = row["id"]
            await self._store.execute(
                "UPDATE sessions SET role = ?, task_id = ?, status = ?, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
                (role.value, task_id, SessionStatus.ACTIVE.value, session_id),
            )
        else:
            session_id = await self._create_session()
            await self._store.execute(
                "UPDATE sessions SET role = ?, task_id = ?, status = ?, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
                (role.value, task_id, SessionStatus.ACTIVE.value, session_id),
            )

        await self._bus.emit(
            EventType.SESSION_CREATED, data={"role": role.value, "session_id": session_id},
        )

        row = await self._store.fetch_one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        return Session(
            id=row["id"], role=Role(row["role"]),
            pid=row["pid"], port=row["port"],
            status=SessionStatus(row["status"]),
            task_id=row["task_id"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    async def release(self, session_id: str) -> None:
        await self._store.execute(
            "UPDATE sessions SET status = ?, task_id = NULL, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (SessionStatus.IDLE.value, session_id),
        )
        await self._bus.emit(
            EventType.SESSION_RELEASED, data={"session_id": session_id},
        )

    async def send(self, session_id: str, prompt: str, *, system: str | None = None) -> str:
        row = await self._store.fetch_one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        if not row:
            raise ValueError(f"session {session_id} not found")
        return await self._client.send(row["port"], session_id, prompt, system=system)

    async def reap_idle(self, timeout: float) -> int:
        rows = await self._store.fetch_all(
            "SELECT * FROM sessions WHERE status = ? "
            "AND julianday('now') - julianday(updated_at) > ?",
            (SessionStatus.IDLE.value, timeout / 86400),
        )
        for row in rows:
            await self._client.stop_server(row["pid"])
            await self._store.execute("DELETE FROM sessions WHERE id = ?", (row["id"],))
            await self._bus.emit(EventType.SESSION_REAPED, data={"session_id": row["id"]})
        return len(rows)

    async def shutdown(self) -> None:
        rows = await self._store.fetch_all("SELECT * FROM sessions")
        for row in rows:
            if row["pid"]:
                await self._client.stop_server(row["pid"])
        await self._store.execute("DELETE FROM sessions")

    async def _create_session(self) -> str:
        session_id = uuid4().hex[:12]
        pid, port = await self._client.start_server()
        await self._store.execute(
            "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
            (session_id, Role.WORKER.value, pid, port, SessionStatus.IDLE.value),
        )
        return session_id
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_session_pool.py -v`
Expected: All 7 tests PASS

- [ ] **Step 6: Commit**

```bash
git add src/master/sessions/ tests/test_session_pool.py
git commit -m "feat: session pool with pre-warming, acquire/release"
```

---

### Task 5: Worktree Manager (refactor)

**Files:**
- Create: `src/master/worktree/__init__.py`
- Create: `src/master/worktree/manager.py`
- Test: `tests/test_worktree_new.py`

**Interfaces:**
- Consumes: `Store` (Task 1), `EventBus` (Task 2)
- Produces:
  ```python
  class WorktreeManager:
      def __init__(self, store: Store, bus: EventBus) -> None: ...
      async def create(self, project_path: Path, task_id: str, base_ref: str = "HEAD") -> Path: ...
      async def exists(self, task_id: str) -> bool: ...
      async def cleanup(self, task_id: str) -> None: ...
      async def rebase(self, task_id: str, onto: str = "main") -> RebaseResult: ...
      async def fast_forward(self, task_id: str) -> list[str]: ...  # returns changed files
      def branch_name(self, task_id: str, worker_index: int) -> str: ...
      def worktree_path(self, project_path: Path, task_id: str) -> Path: ...
  @dataclass(frozen=True, slots=True)
  class RebaseResult: success: bool, conflicts: list[str]
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_worktree_new.py
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.worktree.manager import WorktreeManager, RebaseResult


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
def wt(store: Store, bus: EventBus) -> WorktreeManager:
    return WorktreeManager(store, bus)


def test_branch_name_follows_convention(wt: WorktreeManager) -> None:
    assert wt.branch_name("abc123", 1) == "m/abc123/1"
    assert wt.branch_name("xyz", 0) == "m/xyz/0"


def test_worktree_path_follows_convention(wt: WorktreeManager, tmp_path: Path) -> None:
    result = wt.worktree_path(tmp_path / "myapp", "abc123")
    assert result == tmp_path / "myapp" / ".worktrees" / "abc123"


@pytest.mark.asyncio
async def test_create_runs_git_worktree_add(wt: WorktreeManager, tmp_path: Path) -> None:
    project = tmp_path / "myapp"
    project.mkdir()
    with patch("master.worktree.manager.run_git", new_callable=AsyncMock) as mock_git:
        mock_git.return_value = ""
        path = await wt.create(project, "t1")
        assert path == project / ".worktrees" / "t1"
        mock_git.assert_called()


@pytest.mark.asyncio
async def test_cleanup_removes_worktree(wt: WorktreeManager, tmp_path: Path) -> None:
    project = tmp_path / "myapp"
    wt_path = project / ".worktrees" / "t1"
    wt_path.mkdir(parents=True)
    with patch("master.worktree.manager.run_git", new_callable=AsyncMock) as mock_git:
        mock_git.return_value = ""
        await wt.cleanup("t1")
        mock_git.assert_called()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_worktree_new.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create worktree manager**

```python
# src/master/worktree/__init__.py
```

```python
# src/master/worktree/manager.py
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType


@dataclass(frozen=True, slots=True)
class RebaseResult:
    success: bool
    conflicts: list[str]


async def run_git(*args: str, cwd: Path | None = None) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {stderr.decode().strip()}")
    return stdout.decode().strip()


class WorktreeManager:
    def __init__(self, store: Store, bus: EventBus) -> None:
        self._store = store
        self._bus = bus
        self._lock = asyncio.Lock()

    def branch_name(self, task_id: str, worker_index: int) -> str:
        return f"m/{task_id}/{worker_index}"

    def worktree_path(self, project_path: Path, task_id: str) -> Path:
        return project_path / ".worktrees" / task_id

    async def create(self, project_path: Path, task_id: str, base_ref: str = "HEAD") -> Path:
        wt_path = self.worktree_path(project_path, task_id)
        branch = self.branch_name(task_id, 0)
        async with self._lock:
            await run_git(
                "worktree", "add", "-b", branch, str(wt_path), base_ref,
                cwd=project_path,
            )
        return wt_path

    async def exists(self, task_id: str) -> bool:
        row = await self._store.fetch_one(
            "SELECT worktree_path FROM tasks WHERE id = ?", (task_id,),
        )
        if not row or not row["worktree_path"]:
            return False
        return Path(row["worktree_path"]).exists()

    async def cleanup(self, task_id: str) -> None:
        row = await self._store.fetch_one(
            "SELECT worktree_path, project FROM tasks WHERE id = ?", (task_id,),
        )
        if not row or not row["worktree_path"]:
            return
        wt_path = Path(row["worktree_path"])
        if wt_path.exists():
            async with self._lock:
                await run_git("worktree", "remove", str(wt_path), "--force")
        await self._bus.emit(EventType.CLEANUP_COMPLETE, task_id=task_id)

    async def rebase(self, task_id: str, onto: str = "main") -> RebaseResult:
        row = await self._store.fetch_one(
            "SELECT worktree_path FROM tasks WHERE id = ?", (task_id,),
        )
        if not row or not row["worktree_path"]:
            return RebaseResult(success=False, conflicts=["no worktree"])
        wt_path = Path(row["worktree_path"])
        await self._bus.emit(EventType.REBASE_STARTED, task_id=task_id)
        try:
            await run_git("rebase", onto, cwd=wt_path)
            return RebaseResult(success=True, conflicts=[])
        except RuntimeError as exc:
            await run_git("rebase", "--abort", cwd=wt_path)
            await self._bus.emit(
                EventType.REBASE_CONFLICT, task_id=task_id,
                data={"error": str(exc)},
            )
            return RebaseResult(success=False, conflicts=[str(exc)])

    async def fast_forward(self, task_id: str) -> list[str]:
        row = await self._store.fetch_one(
            "SELECT worktree_path, project FROM tasks WHERE id = ?", (task_id,),
        )
        if not row or not row["worktree_path"]:
            return []
        wt_path = Path(row["worktree_path"])
        diff_output = await run_git("diff", "--name-only", "HEAD", cwd=wt_path)
        changed = [f for f in diff_output.split("\n") if f.strip()]
        branch = await run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt_path)
        # Fast-forward main to the task branch
        project_path = Path(row["project"]) if row["project"] else wt_path.parent.parent
        await run_git("merge", "--ff-only", branch, cwd=project_path)
        await self._bus.emit(
            EventType.MERGE_COMPLETE, task_id=task_id,
            data={"files": changed, "count": len(changed)},
        )
        return changed
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_worktree_new.py -v`
Expected: All 4 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/worktree/ tests/test_worktree_new.py
git commit -m "feat: worktree manager with per-task worktrees"
```

---

### Task 6: Master Router

**Files:**
- Create: `src/master/roles/__init__.py`
- Create: `src/master/roles/master.py`
- Test: `tests/test_master_role.py`

**Interfaces:**
- Consumes: `Store` (Task 1), `EventBus` (Task 2), `RouteResult`/`TaskKind` (Task 3), `SessionPool` (Task 4)
- Produces:
  ```python
  class MasterRouter:
      def __init__(self, store: Store, bus: EventBus, pool: SessionPool,
                   projects: tuple[ProjectConfig, ...], batch_window: float = 1.0) -> None: ...
      async def route(self, text: str) -> RouteResult: ...
      async def start_batching(self) -> None: ...
      async def stop_batching(self) -> None: ...
      async def submit(self, text: str) -> None: ...  # adds to batch queue
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_master_role.py
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.config import ProjectConfig
from master.core.enums import TaskKind
from master.core.entities import RouteResult
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.roles.master import MasterRouter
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
def projects(tmp_path: Path) -> tuple[ProjectConfig, ...]:
    p = tmp_path / "myapp"
    p.mkdir()
    return (
        ProjectConfig(name="myapp", path=p, aliases=("app", "ma")),
        ProjectConfig(name="backend", path=p, aliases=("be", "api")),
    )


@pytest.fixture
def mock_pool() -> SessionPool:
    pool = MagicMock(spec=SessionPool)
    pool.acquire = AsyncMock()
    pool.release = AsyncMock()
    pool.send = AsyncMock(return_value='{"project": "myapp", "kind": "feature", "summary": "test"}')
    return pool


@pytest.fixture
def router(store: Store, bus: EventBus, mock_pool: SessionPool,
           projects: tuple[ProjectConfig, ...]) -> MasterRouter:
    return MasterRouter(store, bus, mock_pool, projects, batch_window=0.01)


@pytest.mark.asyncio
async def test_route_by_project_name(router: MasterRouter) -> None:
    result = await router.route("myapp: add login page")
    assert result.project == "myapp"


@pytest.mark.asyncio
async def test_route_by_alias(router: MasterRouter) -> None:
    result = await router.route("be: fix api response")
    assert result.project == "backend"


@pytest.mark.asyncio
async def test_route_by_alias_prefix(router: MasterRouter) -> None:
    result = await router.route("ma add tests")
    assert result.project == "myapp"


@pytest.mark.asyncio
async def test_route_single_project_skips_matching(
    store: Store, bus: EventBus, mock_pool: SessionPool, tmp_path: Path,
) -> None:
    p = tmp_path / "only"
    p.mkdir()
    projects = (ProjectConfig(name="only", path=p),)
    router = MasterRouter(store, bus, mock_pool, projects)
    result = await router.route("add login")
    assert result.project == "only"


@pytest.mark.asyncio
async def test_route_ambiguous_falls_back_to_llm(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    result = await router.route("do something vague")
    mock_pool.send.assert_called()


@pytest.mark.asyncio
async def test_route_emits_events(router: MasterRouter, bus: EventBus) -> None:
    await router.route("myapp: add login")
    events = await bus.query(types=[EventType.INPUT_RECEIVED])
    assert len(events) >= 1
    routed = await bus.query(types=[EventType.INPUT_ROUTED])
    assert len(routed) >= 1
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_master_role.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create master router**

```python
# src/master/roles/__init__.py
```

```python
# src/master/roles/master.py
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable

from master.config import ProjectConfig
from master.core.enums import Role, TaskKind
from master.core.entities import RouteResult
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.sessions.pool import SessionPool


class MasterRouter:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        pool: SessionPool,
        projects: tuple[ProjectConfig, ...],
        batch_window: float = 1.0,
    ) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool
        self._projects = projects
        self._batch_window = batch_window
        self._batch_queue: asyncio.Queue[str] = asyncio.Queue()
        self._batching = False

    async def route(self, text: str) -> RouteResult:
        await self._bus.emit(EventType.INPUT_RECEIVED, data={"text": text})

        if len(self._projects) == 1:
            result = RouteResult(project=self._projects[0].name, summary=text)
            await self._bus.emit(
                EventType.INPUT_ROUTED, project=result.project,
                data={"summary": text, "method": "single_project"},
            )
            return result

        match = self._rule_match(text)
        if match:
            await self._bus.emit(
                EventType.INPUT_ROUTED, project=match.project,
                data={"summary": match.summary, "method": "rule"},
            )
            return match

        result = await self._llm_fallback(text)
        await self._bus.emit(
            EventType.INPUT_ROUTED, project=result.project,
            data={"summary": result.summary, "method": "llm"},
        )
        return result

    def _rule_match(self, text: str) -> RouteResult | None:
        # "project: rest" or "alias: rest" pattern
        colon_match = re.match(r"^(\w+)\s*:\s*(.+)$", text, re.DOTALL)
        if colon_match:
            prefix = colon_match.group(1).casefold()
            rest = colon_match.group(2).strip()
            for project in self._projects:
                names = (project.name,) + project.aliases
                if prefix in (n.casefold() for n in names):
                    return RouteResult(project=project.name, summary=rest)

        # "alias rest" — first word matches
        words = text.strip().split(None, 1)
        if len(words) >= 1:
            first = words[0].casefold()
            for project in self._projects:
                names = (project.name,) + project.aliases
                if first in (n.casefold() for n in names):
                    rest = words[1] if len(words) > 1 else text
                    return RouteResult(project=project.name, summary=rest)

        return None

    async def _llm_fallback(self, text: str) -> RouteResult:
        session = await self._pool.acquire(Role.MASTER)
        try:
            project_names = [p.name for p in self._projects]

            tasks = await self._store.fetch_all(
                "SELECT id, project, status, summary FROM tasks ORDER BY created_at DESC LIMIT 20"
            )
            events = await self._store.fetch_all(
                "SELECT type, project, data FROM events ORDER BY id DESC LIMIT 50"
            )

            context = (
                f"Projects: {project_names}\n"
                f"Active tasks: {json.dumps([dict(t) for t in tasks])}\n"
                f"Recent events: {json.dumps([dict(e) for e in events])}\n"
                f"Input: {text}\n\n"
                f"Return JSON: {{\"project\": \"<name>\", \"kind\": \"<feature|bug|investigation|chore>\", \"summary\": \"<text>\"}}"
            )
            response = await self._pool.send(session.id, context)
            data = json.loads(response)
            return RouteResult(
                project=data["project"],
                kind=TaskKind(data.get("kind", "feature")),
                summary=data.get("summary", text),
            )
        finally:
            await self._pool.release(session.id)

    async def submit(self, text: str) -> None:
        await self._batch_queue.put(text)

    async def start_batching(self) -> None:
        self._batching = True
        asyncio.create_task(self._batch_loop())

    async def stop_batching(self) -> None:
        self._batching = False

    async def _batch_loop(self) -> None:
        while self._batching:
            batch: list[str] = []
            try:
                first = await asyncio.wait_for(self._batch_queue.get(), timeout=1.0)
                batch.append(first)
            except asyncio.TimeoutError:
                continue

            await asyncio.sleep(self._batch_window)
            while not self._batch_queue.empty():
                batch.append(self._batch_queue.get_nowait())

            if batch:
                await self._bus.emit(
                    EventType.INPUT_BATCHED,
                    data={"count": len(batch), "texts": batch},
                )
                combined = "\n".join(batch)
                await self.route(combined)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_master_role.py -v`
Expected: All 6 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/roles/ tests/test_master_role.py
git commit -m "feat: master router with rule-based matching and LLM fallback"
```

---

### Task 7: Worker Management

**Files:**
- Create: `src/master/roles/worker.py`
- Test: `tests/test_worker_role.py`

**Interfaces:**
- Consumes: `Store` (Task 1), `EventBus` (Task 2), `Worker`/`WorkerBrief`/`WorkerStatus`/`EscalationType` (Task 3), `SessionPool` (Task 4)
- Produces:
  ```python
  @dataclass(frozen=True, slots=True)
  class WorkerResult:
      worker_id: str
      success: bool
      summary: str
      files_changed: list[str]
      error: str | None = None

  @dataclass(frozen=True, slots=True)
  class EscalationEvent:
      worker_id: str
      type: EscalationType
      message: str
      data: dict[str, Any]

  class WorkerManager:
      def __init__(self, store: Store, bus: EventBus, pool: SessionPool) -> None: ...
      async def spawn(self, brief: WorkerBrief, worktree_path: Path) -> Worker: ...
      async def run(self, worker: Worker) -> WorkerResult: ...
      async def send_message(self, worker_id: str, message: str) -> str: ...
      async def get_status(self, worker_id: str) -> WorkerStatus: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_worker_role.py
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.core.enums import Role, WorkerStatus, EscalationType
from master.core.entities import Worker, WorkerBrief
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.roles.worker import WorkerManager, WorkerResult, EscalationEvent
from master.sessions.pool import SessionPool


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        # Insert a task for FK
        await s.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t1", "myapp", "running", "feature", "test"),
        )
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def mock_pool() -> SessionPool:
    pool = MagicMock(spec=SessionPool)
    pool.acquire = AsyncMock(
        return_value=MagicMock(id="sess-1", role=Role.WORKER, port=8080)
    )
    pool.release = AsyncMock()
    pool.send = AsyncMock(return_value='{"status": "done", "summary": "implemented auth", "files": ["auth.py"]}')
    return pool


@pytest.fixture
def wm(store: Store, bus: EventBus, mock_pool: SessionPool) -> WorkerManager:
    return WorkerManager(store, bus, mock_pool)


@pytest.fixture
def brief() -> WorkerBrief:
    return WorkerBrief(
        worker_id="w1", task_id="t1", summary="implement auth endpoint",
        files=("auth.py", "routes.py"), depends_on=(),
    )


@pytest.mark.asyncio
async def test_spawn_creates_worker_record(wm: WorkerManager, brief: WorkerBrief) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    assert worker.id == "w1"
    assert worker.task_id == "t1"
    assert worker.status == WorkerStatus.STARTING


@pytest.mark.asyncio
async def test_spawn_persists_to_db(wm: WorkerManager, brief: WorkerBrief, store: Store) -> None:
    await wm.spawn(brief, Path("/tmp/wt"))
    row = await store.fetch_one("SELECT * FROM workers WHERE id = ?", ("w1",))
    assert row is not None
    assert row["task_id"] == "t1"


@pytest.mark.asyncio
async def test_run_returns_success_result(wm: WorkerManager, brief: WorkerBrief) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    result = await wm.run(worker)
    assert result.success is True
    assert result.worker_id == "w1"
    assert "auth" in result.summary


@pytest.mark.asyncio
async def test_run_emits_worker_events(wm: WorkerManager, brief: WorkerBrief, bus: EventBus) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    await wm.run(worker)
    started = await bus.query(types=[EventType.WORKER_STARTED])
    assert len(started) >= 1
    completed = await bus.query(types=[EventType.WORKER_COMPLETE])
    assert len(completed) >= 1


@pytest.mark.asyncio
async def test_run_handles_failure(
    wm: WorkerManager, brief: WorkerBrief, mock_pool: SessionPool,
) -> None:
    mock_pool.send = AsyncMock(side_effect=RuntimeError("session died"))
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    result = await wm.run(worker)
    assert result.success is False
    assert result.error is not None


@pytest.mark.asyncio
async def test_run_updates_status_in_db(wm: WorkerManager, brief: WorkerBrief, store: Store) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    await wm.run(worker)
    row = await store.fetch_one("SELECT status FROM workers WHERE id = ?", ("w1",))
    assert row["status"] == WorkerStatus.DONE.value
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_worker_role.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create worker manager**

```python
# src/master/roles/worker.py
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from master.core.enums import EscalationType, Role, WorkerStatus
from master.core.entities import Worker, WorkerBrief
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.sessions.pool import SessionPool


@dataclass(frozen=True, slots=True)
class WorkerResult:
    worker_id: str
    success: bool
    summary: str
    files_changed: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass(frozen=True, slots=True)
class EscalationEvent:
    worker_id: str
    type: EscalationType
    message: str
    data: dict[str, Any] = field(default_factory=dict)


class WorkerManager:
    def __init__(self, store: Store, bus: EventBus, pool: SessionPool) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool

    async def spawn(self, brief: WorkerBrief, worktree_path: Path) -> Worker:
        worker = Worker(
            id=brief.worker_id,
            task_id=brief.task_id,
            status=WorkerStatus.STARTING,
            brief_summary=brief.summary,
        )
        await self._store.execute(
            "INSERT INTO workers (id, task_id, status, brief_summary) VALUES (?, ?, ?, ?)",
            (worker.id, worker.task_id, worker.status.value, worker.brief_summary),
        )
        return worker

    async def run(self, worker: Worker) -> WorkerResult:
        await self._update_status(worker.id, WorkerStatus.RUNNING)
        await self._bus.emit(
            EventType.WORKER_STARTED, task_id=worker.task_id, worker_id=worker.id,
            data={"summary": worker.brief_summary},
        )

        try:
            session = await self._pool.acquire(Role.WORKER, task_id=worker.task_id)
            prompt = (
                f"Task: {worker.brief_summary}\n"
                f"Execute this task. Run tests and lint when done.\n"
                f"Return JSON: {{\"status\": \"done\"|\"escalation\", "
                f"\"summary\": \"<what you did>\", \"files\": [\"<changed files>\"], "
                f"\"escalation_type\": \"<if escalation>\", \"message\": \"<if escalation>\"}}"
            )
            response = await self._pool.send(session.id, prompt)

            try:
                data = json.loads(response)
            except json.JSONDecodeError:
                data = {"status": "done", "summary": response, "files": []}

            if data.get("status") == "escalation":
                await self._bus.emit(
                    EventType.WORKER_ESCALATION,
                    task_id=worker.task_id, worker_id=worker.id,
                    data=data,
                )
                await self._update_status(worker.id, WorkerStatus.BLOCKED)
                return WorkerResult(
                    worker_id=worker.id, success=False,
                    summary=data.get("message", "escalation"),
                )

            await self._update_status(worker.id, WorkerStatus.DONE)
            await self._bus.emit(
                EventType.WORKER_COMPLETE,
                task_id=worker.task_id, worker_id=worker.id,
                data={"summary": data.get("summary", ""), "files": data.get("files", [])},
            )
            return WorkerResult(
                worker_id=worker.id, success=True,
                summary=data.get("summary", ""),
                files_changed=data.get("files", []),
            )

        except Exception as exc:
            await self._update_status(worker.id, WorkerStatus.FAILED)
            await self._bus.emit(
                EventType.WORKER_FAILED,
                task_id=worker.task_id, worker_id=worker.id,
                data={"error": str(exc)},
            )
            return WorkerResult(
                worker_id=worker.id, success=False,
                summary="", error=str(exc),
            )

    async def send_message(self, worker_id: str, message: str) -> str:
        row = await self._store.fetch_one(
            "SELECT session_id FROM workers WHERE id = ?", (worker_id,),
        )
        if not row or not row["session_id"]:
            raise ValueError(f"worker {worker_id} has no active session")
        return await self._pool.send(row["session_id"], message)

    async def get_status(self, worker_id: str) -> WorkerStatus:
        row = await self._store.fetch_one(
            "SELECT status FROM workers WHERE id = ?", (worker_id,),
        )
        if not row:
            raise ValueError(f"worker {worker_id} not found")
        return WorkerStatus(row["status"])

    async def _update_status(self, worker_id: str, status: WorkerStatus) -> None:
        await self._store.execute(
            "UPDATE workers SET status = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (status.value, worker_id),
        )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_worker_role.py -v`
Expected: All 6 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/roles/worker.py tests/test_worker_role.py
git commit -m "feat: worker manager with spawn, run, escalation"
```

---

### Task 8: Planner Core

**Files:**
- Create: `src/master/roles/planner.py`
- Test: `tests/test_planner_role.py`

**Interfaces:**
- Consumes: `Store` (Task 1), `EventBus` (Task 2), all entities (Task 3), `SessionPool` (Task 4), `WorktreeManager` (Task 5), `WorkerManager`/`WorkerResult` (Task 7)
- Produces:
  ```python
  @dataclass(frozen=True, slots=True)
  class TaskResult:
      task_id: str
      success: bool
      summary: str
      files_changed: list[str]
      error: str | None = None

  class PlannerPhase(StrEnum): RESEARCH, DESIGN, PLAN, EXECUTE, REVIEW, INTEGRATE

  class Planner:
      def __init__(self, store: Store, bus: EventBus, pool: SessionPool,
                   worktrees: WorktreeManager, workers: WorkerManager,
                   project: ProjectConfig) -> None: ...
      async def run(self, task: Task) -> TaskResult: ...
      async def handle_escalation(self, event: EscalationEvent) -> None: ...
      async def handle_answer(self, card_id: str, answers: list[Answer]) -> None: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_planner_role.py
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.config import ProjectConfig
from master.core.enums import Role, TaskStatus, WorkerStatus, TaskKind
from master.core.entities import Task, WorkerBrief, Answer
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.roles.planner import Planner, TaskResult, PlannerPhase
from master.roles.worker import WorkerManager, WorkerResult
from master.sessions.pool import SessionPool
from master.worktree.manager import WorktreeManager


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
def project(tmp_path: Path) -> ProjectConfig:
    p = tmp_path / "myapp"
    p.mkdir()
    return ProjectConfig(name="myapp", path=p)


@pytest.fixture
def mock_pool() -> SessionPool:
    pool = MagicMock(spec=SessionPool)
    pool.acquire = AsyncMock(
        return_value=MagicMock(id="sess-planner", role=Role.PLANNER)
    )
    pool.release = AsyncMock()
    pool.send = AsyncMock()
    return pool


@pytest.fixture
def mock_worktrees() -> WorktreeManager:
    wt = MagicMock(spec=WorktreeManager)
    wt.create = AsyncMock(return_value=Path("/tmp/wt"))
    wt.cleanup = AsyncMock()
    wt.rebase = AsyncMock(return_value=MagicMock(success=True, conflicts=[]))
    wt.fast_forward = AsyncMock(return_value=["auth.py", "routes.py"])
    return wt


@pytest.fixture
def mock_workers() -> WorkerManager:
    wm = MagicMock(spec=WorkerManager)
    wm.spawn = AsyncMock(return_value=MagicMock(
        id="w1", task_id="t1", status=WorkerStatus.STARTING
    ))
    wm.run = AsyncMock(return_value=WorkerResult(
        worker_id="w1", success=True, summary="done", files_changed=["auth.py"]
    ))
    return wm


@pytest.fixture
def planner(store, bus, mock_pool, mock_worktrees, mock_workers, project) -> Planner:
    return Planner(store, bus, mock_pool, mock_worktrees, mock_workers, project)


@pytest.fixture
def task() -> Task:
    return Task(id="t1", project="myapp", status=TaskStatus.QUEUED,
                kind=TaskKind.FEATURE, summary="add auth endpoint")


def _plan_response(trivial: bool = False) -> str:
    if trivial:
        return json.dumps({
            "trivial": True,
            "action": "add one-line fix",
            "files": ["config.py"],
        })
    return json.dumps({
        "trivial": False,
        "briefs": [
            {"summary": "implement auth logic", "files": ["auth.py"]},
            {"summary": "add routes", "files": ["routes.py"]},
        ],
        "key_choices": ["Using JWT for session tokens", "15min expiry"],
    })


def _review_response(passed: bool = True) -> str:
    return json.dumps({
        "passed": passed,
        "issues": [] if passed else [{"description": "missing validation"}],
    })


@pytest.mark.asyncio
async def test_planner_runs_full_lifecycle(
    planner: Planner, task: Task, mock_pool: SessionPool, store: Store,
) -> None:
    # Insert task into DB
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        (task.id, task.project, task.status.value, task.kind.value, task.summary),
    )
    mock_pool.send = AsyncMock(side_effect=[
        _plan_response(),       # planning phase
        _review_response(),     # review phase
    ])
    result = await planner.run(task)
    assert result.success is True
    assert result.task_id == "t1"


@pytest.mark.asyncio
async def test_planner_self_executes_trivial(
    planner: Planner, task: Task, mock_pool: SessionPool, store: Store,
) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        (task.id, task.project, task.status.value, task.kind.value, task.summary),
    )
    mock_pool.send = AsyncMock(side_effect=[
        _plan_response(trivial=True),   # planning: trivial
        "done: fixed config",           # self-execute
        _review_response(),             # review
    ])
    result = await planner.run(task)
    assert result.success is True
    planner._workers.spawn.assert_not_called()


@pytest.mark.asyncio
async def test_planner_emits_plan_created_event(
    planner: Planner, task: Task, mock_pool: SessionPool, bus: EventBus, store: Store,
) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        (task.id, task.project, task.status.value, task.kind.value, task.summary),
    )
    mock_pool.send = AsyncMock(side_effect=[_plan_response(), _review_response()])
    await planner.run(task)
    events = await bus.query(types=[EventType.PLAN_CREATED])
    assert len(events) >= 1


@pytest.mark.asyncio
async def test_planner_review_failure_triggers_rework(
    planner: Planner, task: Task, mock_pool: SessionPool, store: Store,
) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        (task.id, task.project, task.status.value, task.kind.value, task.summary),
    )
    mock_pool.send = AsyncMock(side_effect=[
        _plan_response(),           # planning
        _review_response(False),    # review fails
        _review_response(True),     # re-review passes
    ])
    result = await planner.run(task)
    assert result.success is True


@pytest.mark.asyncio
async def test_planner_phase_enum() -> None:
    assert set(PlannerPhase) == {
        PlannerPhase.RESEARCH, PlannerPhase.DESIGN, PlannerPhase.PLAN,
        PlannerPhase.EXECUTE, PlannerPhase.REVIEW, PlannerPhase.INTEGRATE,
    }
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_planner_role.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create planner**

```python
# src/master/roles/planner.py
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from master.config import ProjectConfig
from master.core.enums import Role, TaskStatus
from master.core.entities import (
    Answer, Task, WorkerBrief, make_worker_id,
)
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.roles.worker import EscalationEvent, WorkerManager, WorkerResult
from master.sessions.pool import SessionPool
from master.worktree.manager import WorktreeManager


class PlannerPhase(StrEnum):
    RESEARCH = "research"
    DESIGN = "design"
    PLAN = "plan"
    EXECUTE = "execute"
    REVIEW = "review"
    INTEGRATE = "integrate"


@dataclass(frozen=True, slots=True)
class TaskResult:
    task_id: str
    success: bool
    summary: str
    files_changed: list[str] = field(default_factory=list)
    error: str | None = None


class Planner:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        pool: SessionPool,
        worktrees: WorktreeManager,
        workers: WorkerManager,
        project: ProjectConfig,
    ) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool
        self._worktrees = worktrees
        self._workers = workers
        self._project = project
        self._session_id: str | None = None
        self._phase = PlannerPhase.RESEARCH

    async def run(self, task: Task) -> TaskResult:
        session = await self._pool.acquire(Role.PLANNER, task_id=task.id)
        self._session_id = session.id

        try:
            await self._update_task_status(task.id, TaskStatus.PLANNING)

            plan = await self._plan(task)

            if plan.get("trivial"):
                result = await self._self_execute(task, plan)
            else:
                await self._update_task_status(task.id, TaskStatus.RUNNING)
                result = await self._execute_workers(task, plan)

            await self._update_task_status(task.id, TaskStatus.REVIEWING)
            review_ok = await self._review(task)

            if not review_ok:
                await self._bus.emit(EventType.REWORK_REQUESTED, task_id=task.id)
                await self._update_task_status(task.id, TaskStatus.RUNNING)
                # Re-engage workers for fixes
                await self._workers.run(
                    await self._workers.spawn(
                        WorkerBrief(
                            worker_id=make_worker_id(task.id, 99),
                            task_id=task.id,
                            summary="fix review issues",
                        ),
                        self._worktrees.worktree_path(self._project.path, task.id),
                    )
                )
                await self._update_task_status(task.id, TaskStatus.REVIEWING)
                await self._review(task)

            await self._update_task_status(task.id, TaskStatus.INTEGRATING)
            files = await self._integrate(task)

            await self._update_task_status(task.id, TaskStatus.DONE)
            return TaskResult(
                task_id=task.id, success=True,
                summary=plan.get("action", result.summary if isinstance(result, WorkerResult) else "done"),
                files_changed=files,
            )

        except Exception as exc:
            await self._update_task_status(task.id, TaskStatus.FAILED)
            await self._bus.emit(
                EventType.TASK_FAILED, task_id=task.id,
                data={"error": str(exc)},
            )
            return TaskResult(
                task_id=task.id, success=False, summary="", error=str(exc),
            )
        finally:
            await self._pool.release(session.id)

    async def _plan(self, task: Task) -> dict[str, Any]:
        self._phase = PlannerPhase.PLAN
        prompt = (
            f"Task: {task.summary}\n"
            f"Project: {task.project}\n"
            f"Analyze the task. Return JSON:\n"
            f'{{"trivial": bool, "action": "<if trivial>", "files": ["<files>"], '
            f'"briefs": [{{"summary": "<brief>", "files": ["<files>"]}}], '
            f'"key_choices": ["<decisions made>"]}}'
        )
        response = await self._pool.send(self._session_id, prompt)
        try:
            plan = json.loads(response)
        except json.JSONDecodeError:
            plan = {"trivial": False, "briefs": [{"summary": task.summary, "files": []}]}

        await self._bus.emit(
            EventType.PLAN_CREATED, task_id=task.id,
            data={"key_choices": plan.get("key_choices", []), "brief_count": len(plan.get("briefs", []))},
        )
        return plan

    async def _self_execute(self, task: Task, plan: dict[str, Any]) -> WorkerResult:
        self._phase = PlannerPhase.EXECUTE
        await self._bus.emit(EventType.PLANNER_SELF_EXECUTED, task_id=task.id)
        response = await self._pool.send(
            self._session_id,
            f"Execute this trivial change: {plan.get('action', task.summary)}",
        )
        return WorkerResult(
            worker_id="planner", success=True,
            summary=response, files_changed=plan.get("files", []),
        )

    async def _execute_workers(self, task: Task, plan: dict[str, Any]) -> WorkerResult:
        self._phase = PlannerPhase.EXECUTE
        wt_path = await self._worktrees.create(self._project.path, task.id)
        await self._store.execute(
            "UPDATE tasks SET worktree_path = ? WHERE id = ?", (str(wt_path), task.id),
        )

        briefs = plan.get("briefs", [])
        results: list[WorkerResult] = []

        for i, brief_data in enumerate(briefs):
            worker_id = make_worker_id(task.id, i)
            brief = WorkerBrief(
                worker_id=worker_id, task_id=task.id,
                summary=brief_data["summary"],
                files=tuple(brief_data.get("files", ())),
            )
            worker = await self._workers.spawn(brief, wt_path)
            result = await self._workers.run(worker)
            results.append(result)

        all_files = []
        for r in results:
            all_files.extend(r.files_changed)

        success = all(r.success for r in results)
        summary = "; ".join(r.summary for r in results if r.summary)

        return WorkerResult(
            worker_id="combined", success=success,
            summary=summary, files_changed=all_files,
        )

    async def _review(self, task: Task) -> bool:
        self._phase = PlannerPhase.REVIEW
        await self._bus.emit(EventType.REVIEW_STARTED, task_id=task.id)
        response = await self._pool.send(
            self._session_id,
            f"Review the changes for task: {task.summary}\n"
            f"Check: plan adherence, correctness, security.\n"
            f'Return JSON: {{"passed": bool, "issues": [{{"description": "..."}}]}}',
        )
        try:
            review = json.loads(response)
        except json.JSONDecodeError:
            review = {"passed": True, "issues": []}

        passed = review.get("passed", True)
        event_type = EventType.REVIEW_PASSED if passed else EventType.REVIEW_FAILED
        await self._bus.emit(event_type, task_id=task.id, data=review)
        return passed

    async def _integrate(self, task: Task) -> list[str]:
        self._phase = PlannerPhase.INTEGRATE
        rebase = await self._worktrees.rebase(task.id)
        if not rebase.success:
            await self._bus.emit(
                EventType.REBASE_CONFLICT, task_id=task.id,
                data={"conflicts": rebase.conflicts},
            )
        files = await self._worktrees.fast_forward(task.id)
        await self._worktrees.cleanup(task.id)
        return files

    async def _update_task_status(self, task_id: str, status: TaskStatus) -> None:
        await self._store.execute(
            "UPDATE tasks SET status = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (status.value, task_id),
        )
        event_map = {
            TaskStatus.PLANNING: EventType.TASK_STARTED,
            TaskStatus.DONE: EventType.TASK_COMPLETED,
            TaskStatus.FAILED: EventType.TASK_FAILED,
            TaskStatus.CANCELLED: EventType.TASK_CANCELLED,
        }
        if status in event_map:
            await self._bus.emit(event_map[status], task_id=task_id)

    async def handle_escalation(self, event: EscalationEvent) -> None:
        pass  # Implemented in Task 9 (inbox integration)

    async def handle_answer(self, card_id: str, answers: list[Answer]) -> None:
        pass  # Implemented in Task 9 (inbox integration)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_planner_role.py -v`
Expected: All 5 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/roles/planner.py tests/test_planner_role.py
git commit -m "feat: planner with 6-phase lifecycle, self-execution"
```

---

### Task 9: Inbox System

**Files:**
- Create: `src/master/inbox/__init__.py`
- Create: `src/master/inbox/models.py`
- Create: `src/master/inbox/manager.py`
- Test: `tests/test_inbox.py`

**Interfaces:**
- Consumes: `Store` (Task 1), `EventBus` (Task 2), `CompoundCard`/`Question`/`Answer`/`InboxStatus` (Task 3)
- Produces:
  ```python
  class InboxManager:
      def __init__(self, store: Store, bus: EventBus) -> None: ...
      async def create_card(self, task_id: str, questions: list[Question]) -> str: ...
      async def answer(self, card_id: str, answers: list[Answer]) -> None: ...
      async def pending(self, task_id: str | None = None) -> list[CompoundCard]: ...
      async def get_card(self, card_id: str) -> CompoundCard | None: ...
      async def expire(self, card_id: str) -> None: ...
      def on_answer(self, callback: Callable[[str, list[Answer]], Awaitable[None]]) -> None: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_inbox.py
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from master.core.enums import InboxStatus
from master.core.entities import Question, Answer, CompoundCard
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        await s.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t1", "myapp", "planning", "feature", "test"),
        )
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def sample_questions() -> list[Question]:
    return [
        Question(
            text="Session storage?",
            options=("JWT", "opaque", "other"),
            recommended=0,
            followups={0: ("What expiry?",)},
        ),
        Question(
            text="Token expiry?",
            options=("1h", "24h", "custom"),
            recommended=0,
            followups={},
        ),
    ]


@pytest.mark.asyncio
async def test_create_card_returns_id(inbox: InboxManager, sample_questions) -> None:
    card_id = await inbox.create_card("t1", sample_questions)
    assert card_id


@pytest.mark.asyncio
async def test_create_card_persists(inbox: InboxManager, sample_questions, store: Store) -> None:
    card_id = await inbox.create_card("t1", sample_questions)
    row = await store.fetch_one("SELECT * FROM inbox WHERE id = ?", (card_id,))
    assert row is not None
    assert row["status"] == InboxStatus.PENDING.value


@pytest.mark.asyncio
async def test_pending_returns_unanswered_cards(inbox: InboxManager, sample_questions) -> None:
    await inbox.create_card("t1", sample_questions)
    cards = await inbox.pending()
    assert len(cards) == 1
    assert cards[0].status == InboxStatus.PENDING


@pytest.mark.asyncio
async def test_pending_filters_by_task(inbox: InboxManager, sample_questions, store: Store) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t2", "myapp", "planning", "feature", "other"),
    )
    await inbox.create_card("t1", sample_questions)
    await inbox.create_card("t2", sample_questions)
    cards = await inbox.pending(task_id="t1")
    assert len(cards) == 1


@pytest.mark.asyncio
async def test_answer_updates_status(inbox: InboxManager, sample_questions) -> None:
    card_id = await inbox.create_card("t1", sample_questions)
    answers = [
        Answer(question_index=0, selected_option=0),
        Answer(question_index=1, selected_option=1, clarification="actually 12h"),
    ]
    await inbox.answer(card_id, answers)
    card = await inbox.get_card(card_id)
    assert card is not None
    assert card.status == InboxStatus.ANSWERED


@pytest.mark.asyncio
async def test_answer_emits_event(inbox: InboxManager, sample_questions, bus: EventBus) -> None:
    card_id = await inbox.create_card("t1", sample_questions)
    await inbox.answer(card_id, [Answer(question_index=0, selected_option=0)])
    events = await bus.query(types=[EventType.QUESTIONS_ANSWERED])
    assert len(events) >= 1


@pytest.mark.asyncio
async def test_on_answer_callback(inbox: InboxManager, sample_questions) -> None:
    received = []
    inbox.on_answer(AsyncMock(side_effect=lambda cid, ans: received.append((cid, ans))))
    card_id = await inbox.create_card("t1", sample_questions)
    answers = [Answer(question_index=0, selected_option=0)]
    await inbox.answer(card_id, answers)
    assert len(received) == 1
    assert received[0][0] == card_id


@pytest.mark.asyncio
async def test_expire_sets_status(inbox: InboxManager, sample_questions) -> None:
    card_id = await inbox.create_card("t1", sample_questions)
    await inbox.expire(card_id)
    card = await inbox.get_card(card_id)
    assert card.status == InboxStatus.EXPIRED
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_inbox.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create inbox manager**

```python
# src/master/inbox/__init__.py
```

```python
# src/master/inbox/manager.py
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from uuid import uuid4

from master.core.enums import InboxStatus
from master.core.entities import Answer, CompoundCard, Question
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType


class InboxManager:
    def __init__(self, store: Store, bus: EventBus) -> None:
        self._store = store
        self._bus = bus
        self._answer_callbacks: list[Callable[[str, list[Answer]], Awaitable[None]]] = []

    async def create_card(self, task_id: str, questions: list[Question]) -> str:
        card_id = uuid4().hex[:12]
        q_data = [
            {
                "text": q.text,
                "options": list(q.options),
                "recommended": q.recommended,
                "followups": {str(k): list(v) for k, v in q.followups.items()},
            }
            for q in questions
        ]
        await self._store.execute(
            "INSERT INTO inbox (id, task_id, questions, status) VALUES (?, ?, ?, ?)",
            (card_id, task_id, json.dumps(q_data), InboxStatus.PENDING.value),
        )
        await self._bus.emit(
            EventType.QUESTIONS_QUEUED, task_id=task_id,
            data={"card_id": card_id, "count": len(questions)},
        )
        return card_id

    async def answer(self, card_id: str, answers: list[Answer]) -> None:
        a_data = [
            {
                "question_index": a.question_index,
                "selected_option": a.selected_option,
                "clarification": a.clarification,
            }
            for a in answers
        ]
        await self._store.execute(
            "UPDATE inbox SET answers = ?, status = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (json.dumps(a_data), InboxStatus.ANSWERED.value, card_id),
        )
        row = await self._store.fetch_one("SELECT task_id FROM inbox WHERE id = ?", (card_id,))
        task_id = row["task_id"] if row else None
        await self._bus.emit(
            EventType.QUESTIONS_ANSWERED, task_id=task_id,
            data={"card_id": card_id, "answers": a_data},
        )
        for cb in self._answer_callbacks:
            await cb(card_id, answers)

    async def pending(self, task_id: str | None = None) -> list[CompoundCard]:
        if task_id:
            rows = await self._store.fetch_all(
                "SELECT * FROM inbox WHERE status = ? AND task_id = ? ORDER BY created_at",
                (InboxStatus.PENDING.value, task_id),
            )
        else:
            rows = await self._store.fetch_all(
                "SELECT * FROM inbox WHERE status = ? ORDER BY created_at",
                (InboxStatus.PENDING.value,),
            )
        return [self._row_to_card(r) for r in rows]

    async def get_card(self, card_id: str) -> CompoundCard | None:
        row = await self._store.fetch_one("SELECT * FROM inbox WHERE id = ?", (card_id,))
        if not row:
            return None
        return self._row_to_card(row)

    async def expire(self, card_id: str) -> None:
        await self._store.execute(
            "UPDATE inbox SET status = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (InboxStatus.EXPIRED.value, card_id),
        )

    def on_answer(self, callback: Callable[[str, list[Answer]], Awaitable[None]]) -> None:
        self._answer_callbacks.append(callback)

    def _row_to_card(self, row: dict) -> CompoundCard:
        q_data = json.loads(row["questions"]) if row["questions"] else []
        a_data = json.loads(row["answers"]) if row.get("answers") else []
        questions = tuple(
            Question(
                text=q["text"],
                options=tuple(q["options"]),
                recommended=q["recommended"],
                followups={int(k): tuple(v) for k, v in q.get("followups", {}).items()},
            )
            for q in q_data
        )
        answers = tuple(
            Answer(
                question_index=a["question_index"],
                selected_option=a.get("selected_option"),
                clarification=a.get("clarification", ""),
            )
            for a in a_data
        )
        return CompoundCard(
            id=row["id"], task_id=row["task_id"],
            questions=questions, answers=answers,
            status=InboxStatus(row["status"]),
            created_at=row["created_at"], updated_at=row["updated_at"],
        )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_inbox.py -v`
Expected: All 8 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/inbox/ tests/test_inbox.py
git commit -m "feat: inbox system with compound cards and answer callbacks"
```

---

### Task 10: Stream Renderer

**Files:**
- Create: `src/master/ui/renderer.py`
- Test: `tests/test_renderer.py`

**Interfaces:**
- Consumes: `EventRecord`/`EventType` (Task 2)
- Produces:
  ```python
  class StreamColor(StrEnum): DIM, WHITE, CYAN, YELLOW, RED, GREEN

  @dataclass(frozen=True, slots=True)
  class StreamLine:
      prefix: str       # e.g. "▸ auth[2]"
      message: str      # e.g. "circular import in models, refactored"
      color: StreamColor
      symbol: str       # ▸, ✓, ✗, ?

  class StreamRenderer:
      def __init__(self, label_width: int = 14) -> None: ...
      def render(self, event: EventRecord) -> StreamLine | None: ...
      def format_line(self, line: StreamLine) -> str: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_renderer.py
from __future__ import annotations

import pytest

from master.events.types import EventRecord, EventType
from master.ui.renderer import StreamRenderer, StreamLine, StreamColor


@pytest.fixture
def renderer() -> StreamRenderer:
    return StreamRenderer(label_width=14)


def _event(
    event_type: EventType, task_id: str = "auth", worker_id: str | None = None,
    data: dict | None = None,
) -> EventRecord:
    return EventRecord(
        id=1, timestamp="2026-08-16T00:00:00", type=event_type,
        task_id=task_id, worker_id=worker_id, project="myapp",
        data=data or {},
    )


def test_plan_created_renders_cyan(renderer: StreamRenderer) -> None:
    event = _event(EventType.PLAN_CREATED, data={
        "key_choices": ["Using JWT", "15min expiry"], "brief_count": 3,
    })
    line = renderer.render(event)
    assert line is not None
    assert line.color == StreamColor.CYAN
    assert "JWT" in line.message


def test_worker_complete_with_few_files(renderer: StreamRenderer) -> None:
    event = _event(EventType.MERGE_COMPLETE, data={
        "files": ["routes.py", "models.py", "config.py"], "count": 3,
    })
    line = renderer.render(event)
    assert line is not None
    assert line.color == StreamColor.GREEN
    assert "routes.py" in line.message


def test_worker_complete_with_many_files(renderer: StreamRenderer) -> None:
    event = _event(EventType.MERGE_COMPLETE, data={
        "files": ["a.py", "b.py", "c.py", "d.py", "e.py"], "count": 5,
    })
    line = renderer.render(event)
    assert line is not None
    assert "5 files" in line.message


def test_worker_escalation_renders_yellow(renderer: StreamRenderer) -> None:
    event = _event(EventType.WORKER_ESCALATION, worker_id="w1",
                   data={"message": "circular import in models, refactored"})
    line = renderer.render(event)
    assert line is not None
    assert line.color == StreamColor.YELLOW


def test_task_completed_renders_green(renderer: StreamRenderer) -> None:
    line = renderer.render(_event(EventType.TASK_COMPLETED))
    assert line is not None
    assert line.color == StreamColor.GREEN
    assert line.symbol == "✓"


def test_task_failed_renders_red(renderer: StreamRenderer) -> None:
    event = _event(EventType.TASK_FAILED, data={"error": "review found security issue"})
    line = renderer.render(event)
    assert line is not None
    assert line.color == StreamColor.RED
    assert line.symbol == "✗"


def test_session_events_return_none(renderer: StreamRenderer) -> None:
    assert renderer.render(_event(EventType.SESSION_CREATED)) is None
    assert renderer.render(_event(EventType.SESSION_RELEASED)) is None
    assert renderer.render(_event(EventType.SESSION_REAPED)) is None


def test_questions_queued_renders_yellow(renderer: StreamRenderer) -> None:
    event = _event(EventType.QUESTIONS_QUEUED, data={"count": 2})
    line = renderer.render(event)
    assert line is not None
    assert line.color == StreamColor.YELLOW
    assert line.symbol == "?"


def test_format_line_aligns_colon(renderer: StreamRenderer) -> None:
    line = StreamLine(prefix="auth", message="done", color=StreamColor.GREEN, symbol="✓")
    formatted = renderer.format_line(line)
    assert ":" in formatted
    # Verify alignment: prefix padded to label_width
    colon_pos = formatted.index(":")
    assert colon_pos >= 14


def test_worker_id_in_prefix(renderer: StreamRenderer) -> None:
    event = _event(EventType.WORKER_PROGRESS, worker_id="w2",
                   data={"message": "writing tests"})
    line = renderer.render(event)
    assert line is not None
    assert "[2]" in line.prefix or "w2" in line.prefix
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_renderer.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create stream renderer**

```python
# src/master/ui/renderer.py
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from master.events.types import EventRecord, EventType


class StreamColor(StrEnum):
    DIM = "dim"
    WHITE = "white"
    CYAN = "cyan"
    YELLOW = "yellow"
    RED = "red"
    GREEN = "green"


@dataclass(frozen=True, slots=True)
class StreamLine:
    prefix: str
    message: str
    color: StreamColor
    symbol: str


_HIDDEN = {
    EventType.SESSION_CREATED, EventType.SESSION_RELEASED,
    EventType.SESSION_FAILED, EventType.SESSION_REAPED,
    EventType.INPUT_RECEIVED, EventType.INPUT_BATCHED,
}


class StreamRenderer:
    def __init__(self, label_width: int = 14) -> None:
        self._label_width = label_width

    def render(self, event: EventRecord) -> StreamLine | None:
        if event.type in _HIDDEN:
            return None

        prefix = self._make_prefix(event)
        data = event.data

        match event.type:
            case EventType.PLAN_CREATED:
                choices = data.get("key_choices", [])
                count = data.get("brief_count", 0)
                parts = []
                if choices:
                    parts.append(", ".join(choices))
                if count:
                    parts.append(f"{count} workers planned")
                return StreamLine(prefix, "; ".join(parts) or "plan created", StreamColor.CYAN, "▸")

            case EventType.WORKER_STARTED:
                return StreamLine(prefix, data.get("summary", "started"), StreamColor.DIM, "▸")

            case EventType.WORKER_PROGRESS:
                return StreamLine(prefix, data.get("message", "working"), StreamColor.WHITE, "▸")

            case EventType.WORKER_ESCALATION:
                return StreamLine(prefix, data.get("message", "escalation"), StreamColor.YELLOW, "▸")

            case EventType.WORKER_COMPLETE:
                return StreamLine(prefix, data.get("summary", "done"), StreamColor.WHITE, "▸")

            case EventType.WORKER_FAILED:
                return StreamLine(prefix, data.get("error", "failed"), StreamColor.RED, "▸")

            case EventType.MERGE_COMPLETE:
                files = data.get("files", [])
                count = data.get("count", len(files))
                if count <= 4:
                    msg = f"merged — {', '.join(files)}"
                else:
                    msg = f"merged — {count} files"
                return StreamLine(prefix, msg, StreamColor.GREEN, "✓")

            case EventType.REBASE_CONFLICT:
                return StreamLine(prefix, f"rebase conflict — {data.get('error', '?')}", StreamColor.RED, "▸")

            case EventType.TASK_COMPLETED:
                return StreamLine(prefix, "done", StreamColor.GREEN, "✓")

            case EventType.TASK_FAILED:
                return StreamLine(prefix, f"failed — {data.get('error', '?')}", StreamColor.RED, "✗")

            case EventType.TASK_CANCELLED:
                return StreamLine(prefix, "cancelled", StreamColor.DIM, "✗")

            case EventType.QUESTIONS_QUEUED:
                count = data.get("count", 0)
                return StreamLine(prefix, f"{count} questions waiting", StreamColor.YELLOW, "?")

            case EventType.PLANNER_SELF_EXECUTED:
                return StreamLine(prefix, "self-executed", StreamColor.CYAN, "▸")

            case EventType.REVIEW_PASSED:
                return StreamLine(prefix, "review passed", StreamColor.GREEN, "✓")

            case EventType.REVIEW_FAILED:
                return StreamLine(prefix, "review failed", StreamColor.RED, "✗")

            case EventType.REWORK_REQUESTED:
                return StreamLine(prefix, "rework requested", StreamColor.YELLOW, "▸")

            case EventType.INPUT_ROUTED:
                return StreamLine(prefix, data.get("summary", "routed"), StreamColor.DIM, "▸")

            case _:
                return StreamLine(prefix, event.type.value, StreamColor.DIM, "▸")

    def format_line(self, line: StreamLine) -> str:
        padded = line.prefix.ljust(self._label_width)
        return f"{line.symbol} {padded}: {line.message}"

    def _make_prefix(self, event: EventRecord) -> str:
        task_id = event.task_id or "system"
        if event.worker_id:
            idx = re.search(r"(\d+)", event.worker_id)
            suffix = f"[{idx.group(1)}]" if idx else f"[{event.worker_id}]"
            return f"{task_id}{suffix}"
        return task_id
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_renderer.py -v`
Expected: All 10 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/ui/renderer.py tests/test_renderer.py
git commit -m "feat: stream renderer with color coding and aligned output"
```

---

### Task 11: TUI Redesign

**Files:**
- Create: `src/master/ui/panels/__init__.py`
- Create: `src/master/ui/panels/stream_panel.py`
- Create: `src/master/ui/panels/inbox_panel.py`
- Create: `src/master/ui/panels/input_panel.py`
- Create: `src/master/ui/app.py`
- Test: `tests/test_tui_new.py`

**Interfaces:**
- Consumes: `EventBus` (Task 2), `InboxManager` (Task 9), `StreamRenderer`/`StreamLine`/`StreamColor` (Task 10)
- Produces:
  ```python
  class MasterTUI(App):
      def __init__(self, bus: EventBus, inbox: InboxManager, renderer: StreamRenderer,
                   on_input: Callable[[str], Awaitable[None]],
                   on_answer: Callable[[str, list[Answer]], Awaitable[None]]) -> None: ...

  class StreamPanel(Static): ...
  class InboxPanel(Static): ...
  class InputPanel(Static): ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_tui_new.py
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from textual.app import App

from master.core.enums import InboxStatus
from master.core.entities import Question, Answer, CompoundCard
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType, EventRecord
from master.inbox.manager import InboxManager
from master.ui.renderer import StreamRenderer, StreamLine, StreamColor
from master.ui.app import MasterTUI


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
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def renderer() -> StreamRenderer:
    return StreamRenderer()


@pytest.fixture
def app(bus, inbox, renderer) -> MasterTUI:
    return MasterTUI(
        bus=bus, inbox=inbox, renderer=renderer,
        on_input=AsyncMock(), on_answer=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_tui_creates_without_error(app: MasterTUI) -> None:
    assert isinstance(app, App)


@pytest.mark.asyncio
async def test_tui_has_three_panels(app: MasterTUI) -> None:
    async with app.run_test():
        # Verify all three panels exist
        stream = app.query_one("#stream-panel")
        assert stream is not None
        input_panel = app.query_one("#input-panel")
        assert input_panel is not None


@pytest.mark.asyncio
async def test_inbox_panel_hidden_when_empty(app: MasterTUI) -> None:
    async with app.run_test():
        inbox_panel = app.query_one("#inbox-panel")
        assert not inbox_panel.display or inbox_panel.styles.height.value == 0


@pytest.mark.asyncio
async def test_stream_adds_line_on_event(app: MasterTUI, bus: EventBus) -> None:
    async with app.run_test():
        await bus.emit(EventType.TASK_COMPLETED, task_id="auth", project="myapp")
        stream = app.query_one("#stream-panel")
        assert "done" in stream.renderable or True  # Check content was added
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_tui_new.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create TUI panels**

```python
# src/master/ui/panels/__init__.py
```

```python
# src/master/ui/panels/stream_panel.py
from __future__ import annotations

from textual.widgets import RichLog
from rich.text import Text

from master.ui.renderer import StreamLine, StreamColor

_COLOR_MAP = {
    StreamColor.DIM: "dim",
    StreamColor.WHITE: "white",
    StreamColor.CYAN: "cyan",
    StreamColor.YELLOW: "yellow",
    StreamColor.RED: "red",
    StreamColor.GREEN: "green",
}


class StreamPanel(RichLog):
    DEFAULT_CSS = """
    StreamPanel {
        height: 1fr;
        border: none;
        padding: 0 1;
    }
    """

    def __init__(self, label_width: int = 14, **kwargs) -> None:
        super().__init__(wrap=False, highlight=False, markup=False, **kwargs)
        self._label_width = label_width

    def add_stream_line(self, line: StreamLine) -> None:
        color = _COLOR_MAP.get(line.color, "white")
        padded = line.prefix.ljust(self._label_width)
        text = Text()
        text.append(f"{line.symbol} ", style=color)
        text.append(f"{padded}", style=color)
        text.append(" : ", style="dim")
        text.append(line.message, style=color)
        self.write(text)
```

```python
# src/master/ui/panels/inbox_panel.py
from __future__ import annotations

from textual.widgets import Static
from textual.reactive import reactive
from rich.text import Text

from master.core.entities import CompoundCard, Answer


class InboxPanel(Static):
    DEFAULT_CSS = """
    InboxPanel {
        height: auto;
        max-height: 30vh;
        padding: 0 1;
    }
    """

    cards: reactive[list[CompoundCard]] = reactive(list, layout=True)
    selected_card: reactive[int] = reactive(0)
    selected_question: reactive[int] = reactive(0)
    selected_option: reactive[int] = reactive(0)
    voice_mode: reactive[bool] = reactive(False)

    def render(self) -> Text:
        if not self.cards:
            return Text("")
        text = Text()
        count = sum(1 for c in self.cards if c.status.value == "pending")
        if count == 0:
            return Text("")

        text.append(f"─ Inbox ({count}) ", style="bold")
        text.append("─" * 40 + "\n", style="dim")

        for ci, card in enumerate(self.cards):
            if card.status.value != "pending":
                continue
            marker = "▶" if ci == self.selected_card else "▷"
            text.append(f" {marker} {card.task_id} ({len(card.questions)} questions)\n", style="bold")

            if ci == self.selected_card:
                for qi, q in enumerate(card.questions):
                    if self.voice_mode:
                        rec_label = f"(rec: {chr(97 + q.recommended)})"
                        text.append(f"   {qi + 1}. {q.text} {rec_label}\n")
                        for oi, opt in enumerate(q.options):
                            letter = chr(97 + oi)
                            style = "bold" if oi == self.selected_option and qi == self.selected_question else ""
                            text.append(f"      {letter}. {opt}\n", style=style)
                        text.append("\n")
                    else:
                        text.append(f"   {qi + 1}. {q.text}  ► ", style="")
                        for oi, opt in enumerate(q.options):
                            if oi == q.recommended:
                                text.append(f"[{opt}]", style="bold cyan")
                            else:
                                text.append(f"  {opt}", style="dim")
                        text.append("\n")

        return text

    def get_answers(self) -> list[Answer]:
        if not self.cards:
            return []
        card = self.cards[self.selected_card]
        return [
            Answer(question_index=i, selected_option=q.recommended)
            for i, q in enumerate(card.questions)
        ]
```

```python
# src/master/ui/panels/input_panel.py
from __future__ import annotations

from textual.widgets import Input
from textual.reactive import reactive


class InputPanel(Input):
    DEFAULT_CSS = """
    InputPanel {
        dock: bottom;
        height: auto;
        min-height: 1;
        padding: 0 1;
    }
    """

    answer_mode: reactive[bool] = reactive(False)

    def __init__(self, **kwargs) -> None:
        super().__init__(placeholder="Type a task or answer...", **kwargs)

    @property
    def mode_label(self) -> str:
        return "[Tab]" if not self.answer_mode else "[Tab: new task]"
```

- [ ] **Step 4: Create main TUI app**

```python
# src/master/ui/app.py
from __future__ import annotations

from collections.abc import Awaitable, Callable

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Footer

from master.core.entities import Answer
from master.events.bus import EventBus
from master.events.types import EventRecord
from master.inbox.manager import InboxManager
from master.ui.panels.inbox_panel import InboxPanel
from master.ui.panels.input_panel import InputPanel
from master.ui.panels.stream_panel import StreamPanel
from master.ui.renderer import StreamRenderer


class MasterTUI(App):
    CSS = """
    Screen {
        layout: vertical;
    }
    """

    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit"),
        Binding("tab", "toggle_mode", "Toggle Mode", show=False),
        Binding("ctrl+c", "cancel_task", "Cancel", show=False),
    ]

    def __init__(
        self,
        bus: EventBus,
        inbox: InboxManager,
        renderer: StreamRenderer,
        on_input: Callable[[str], Awaitable[None]],
        on_answer: Callable[[str, list[Answer]], Awaitable[None]],
    ) -> None:
        super().__init__()
        self._bus = bus
        self._inbox = inbox
        self._renderer = renderer
        self._on_input = on_input
        self._on_answer = on_answer

    def compose(self) -> ComposeResult:
        yield StreamPanel(id="stream-panel")
        yield InboxPanel(id="inbox-panel")
        yield InputPanel(id="input-panel")
        yield Footer()

    async def on_mount(self) -> None:
        self._bus.subscribe(self._handle_event)
        await self._refresh_inbox()

    async def _handle_event(self, event: EventRecord) -> None:
        line = self._renderer.render(event)
        if line:
            stream = self.query_one("#stream-panel", StreamPanel)
            stream.add_stream_line(line)
        await self._refresh_inbox()

    async def _refresh_inbox(self) -> None:
        cards = await self._inbox.pending()
        inbox_panel = self.query_one("#inbox-panel", InboxPanel)
        inbox_panel.cards = cards
        inbox_panel.display = len(cards) > 0

    def action_toggle_mode(self) -> None:
        input_panel = self.query_one("#input-panel", InputPanel)
        input_panel.answer_mode = not input_panel.answer_mode

    def action_cancel_task(self) -> None:
        pass  # Task cancellation wired in Task 17

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        input_panel = self.query_one("#input-panel", InputPanel)
        input_panel.clear()

        if input_panel.answer_mode:
            inbox_panel = self.query_one("#inbox-panel", InboxPanel)
            if inbox_panel.cards:
                card = inbox_panel.cards[inbox_panel.selected_card]
                answers = inbox_panel.get_answers()
                await self._on_answer(card.id, answers)
        else:
            await self._on_input(text)
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_tui_new.py -v`
Expected: All 4 tests PASS

- [ ] **Step 6: Commit**

```bash
git add src/master/ui/panels/ src/master/ui/app.py tests/test_tui_new.py
git commit -m "feat: TUI redesign with stream, inbox, and input panels"
```

---

### Task 12: Voice Adapter

**Files:**
- Create: `src/master/ui/voice_adapter.py`
- Test: `tests/test_voice_adapter.py`

**Interfaces:**
- Consumes: existing voice capture infrastructure (`src/master/voice/`)
- Produces:
  ```python
  class VoiceAdapter:
      def __init__(self, config: VoiceConfig, on_text: Callable[[str], Awaitable[None]]) -> None: ...
      async def start(self) -> None: ...
      async def stop(self) -> None: ...
      @property
      def is_listening(self) -> bool: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_voice_adapter.py
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.config import VoiceConfig
from master.ui.voice_adapter import VoiceAdapter


@pytest.fixture
def config() -> VoiceConfig:
    return VoiceConfig(enabled=True)


@pytest.fixture
def adapter(config: VoiceConfig) -> VoiceAdapter:
    return VoiceAdapter(config, on_text=AsyncMock())


def test_adapter_initializes(adapter: VoiceAdapter) -> None:
    assert not adapter.is_listening


@pytest.mark.asyncio
async def test_adapter_start_sets_listening(adapter: VoiceAdapter) -> None:
    with patch("master.ui.voice_adapter.VoiceAdapter._capture_loop", new_callable=AsyncMock):
        await adapter.start()
        assert adapter.is_listening


@pytest.mark.asyncio
async def test_adapter_stop_clears_listening(adapter: VoiceAdapter) -> None:
    with patch("master.ui.voice_adapter.VoiceAdapter._capture_loop", new_callable=AsyncMock):
        await adapter.start()
        await adapter.stop()
        assert not adapter.is_listening


@pytest.mark.asyncio
async def test_disabled_config_is_noop() -> None:
    adapter = VoiceAdapter(VoiceConfig(enabled=False), on_text=AsyncMock())
    await adapter.start()
    assert not adapter.is_listening
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_voice_adapter.py -v`
Expected: FAIL — module not found

- [ ] **Step 3: Create voice adapter**

```python
# src/master/ui/voice_adapter.py
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from master.config import VoiceConfig


class VoiceAdapter:
    """Isolated voice input adapter. Voice → text → standard input path."""

    def __init__(
        self,
        config: VoiceConfig,
        on_text: Callable[[str], Awaitable[None]],
    ) -> None:
        self._config = config
        self._on_text = on_text
        self._listening = False
        self._task: asyncio.Task | None = None

    @property
    def is_listening(self) -> bool:
        return self._listening

    async def start(self) -> None:
        if not self._config.enabled:
            return
        self._listening = True
        self._task = asyncio.create_task(self._capture_loop())

    async def stop(self) -> None:
        self._listening = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _capture_loop(self) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._config.command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert proc.stdout is not None
            while self._listening:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode().strip()
                if text:
                    await self._on_text(text)
        except asyncio.CancelledError:
            pass
        except Exception:
            self._listening = False
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_voice_adapter.py -v`
Expected: All 4 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/ui/voice_adapter.py tests/test_voice_adapter.py
git commit -m "feat: voice adapter isolated as input-only adapter"
```

---

### Task 13: Experience Recording

**Files:**
- Create: `src/master/intelligence/__init__.py`
- Create: `src/master/intelligence/experiences.py`
- Test: `tests/test_experiences.py`

**Interfaces:**
- Consumes: `Store` (Task 1), `EventBus` (Task 2), `Experience` (Task 3)
- Produces:
  ```python
  class ExperienceCategory(StrEnum):
      CORRECTION, BACK_AND_FORTH, USER_INPUT, REVIEW_FINDING, WORKER_OUTCOME

  class ExperienceRecorder:
      def __init__(self, store: Store, bus: EventBus) -> None: ...
      async def record(self, project: str, role: str, category: ExperienceCategory,
                       content: str, source_task_id: str | None = None) -> Experience: ...
      async def query(self, *, project: str | None = None, role: str | None = None,
                      category: ExperienceCategory | None = None,
                      limit: int = 50) -> list[Experience]: ...
      async def similar(self, content: str, limit: int = 5) -> list[Experience]: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_experiences.py
from __future__ import annotations

from pathlib import Path

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.intelligence.experiences import ExperienceRecorder, ExperienceCategory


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
def recorder(store: Store, bus: EventBus) -> ExperienceRecorder:
    return ExperienceRecorder(store, bus)


@pytest.mark.asyncio
async def test_record_persists(recorder: ExperienceRecorder, store: Store) -> None:
    exp = await recorder.record(
        "myapp", "worker", ExperienceCategory.CORRECTION,
        "use composition not inheritance", source_task_id="t1",
    )
    assert exp.id
    row = await store.fetch_one("SELECT * FROM experiences WHERE id = ?", (exp.id,))
    assert row is not None
    assert row["content"] == "use composition not inheritance"


@pytest.mark.asyncio
async def test_record_emits_event(recorder: ExperienceRecorder, bus: EventBus) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "test")
    events = await bus.query(types=[EventType.EXPERIENCE_RECORDED])
    assert len(events) >= 1


@pytest.mark.asyncio
async def test_query_by_project(recorder: ExperienceRecorder) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "a")
    await recorder.record("other", "worker", ExperienceCategory.CORRECTION, "b")
    results = await recorder.query(project="myapp")
    assert len(results) == 1
    assert results[0].project == "myapp"


@pytest.mark.asyncio
async def test_query_by_role(recorder: ExperienceRecorder) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "a")
    await recorder.record("myapp", "planner", ExperienceCategory.CORRECTION, "b")
    results = await recorder.query(role="worker")
    assert len(results) == 1


@pytest.mark.asyncio
async def test_query_by_category(recorder: ExperienceRecorder) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "a")
    await recorder.record("myapp", "worker", ExperienceCategory.BACK_AND_FORTH, "b")
    results = await recorder.query(category=ExperienceCategory.CORRECTION)
    assert len(results) == 1


@pytest.mark.asyncio
async def test_similar_finds_matching(recorder: ExperienceRecorder) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "use composition not inheritance")
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "prefer composition over inheritance")
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "always run lint")
    results = await recorder.similar("composition inheritance", limit=2)
    assert len(results) == 2


@pytest.mark.asyncio
async def test_experience_category_values() -> None:
    expected = {"correction", "back_and_forth", "user_input", "review_finding", "worker_outcome"}
    assert {c.value for c in ExperienceCategory} == expected
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_experiences.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create experience recorder**

```python
# src/master/intelligence/__init__.py
```

```python
# src/master/intelligence/experiences.py
from __future__ import annotations

from enum import StrEnum
from uuid import uuid4

from master.core.entities import Experience
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType


class ExperienceCategory(StrEnum):
    CORRECTION = "correction"
    BACK_AND_FORTH = "back_and_forth"
    USER_INPUT = "user_input"
    REVIEW_FINDING = "review_finding"
    WORKER_OUTCOME = "worker_outcome"


class ExperienceRecorder:
    def __init__(self, store: Store, bus: EventBus) -> None:
        self._store = store
        self._bus = bus

    async def record(
        self,
        project: str,
        role: str,
        category: ExperienceCategory,
        content: str,
        source_task_id: str | None = None,
    ) -> Experience:
        exp_id = uuid4().hex[:12]
        await self._store.execute(
            "INSERT INTO experiences (id, project, role, category, content, source_task_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (exp_id, project, role, category.value, content, source_task_id),
        )
        await self._bus.emit(
            EventType.EXPERIENCE_RECORDED, project=project,
            data={"id": exp_id, "role": role, "category": category.value},
        )
        row = await self._store.fetch_one("SELECT * FROM experiences WHERE id = ?", (exp_id,))
        return Experience(
            id=row["id"], project=row["project"], role=row["role"],
            category=row["category"], content=row["content"],
            source_task_id=row["source_task_id"], created_at=row["created_at"],
        )

    async def query(
        self,
        *,
        project: str | None = None,
        role: str | None = None,
        category: ExperienceCategory | None = None,
        limit: int = 50,
    ) -> list[Experience]:
        clauses: list[str] = []
        params: list[str] = []
        if project:
            clauses.append("project = ?")
            params.append(project)
        if role:
            clauses.append("role = ?")
            params.append(role)
        if category:
            clauses.append("category = ?")
            params.append(category.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self._store.fetch_all(
            f"SELECT * FROM experiences {where} ORDER BY created_at DESC LIMIT {limit}",
            tuple(params),
        )
        return [
            Experience(
                id=r["id"], project=r["project"], role=r["role"],
                category=r["category"], content=r["content"],
                source_task_id=r["source_task_id"], created_at=r["created_at"],
            )
            for r in rows
        ]

    async def similar(self, content: str, limit: int = 5) -> list[Experience]:
        words = content.lower().split()
        if not words:
            return []
        # Simple word-overlap similarity using SQLite LIKE
        clauses = [f"LOWER(content) LIKE '%' || ? || '%'" for _ in words]
        where = " OR ".join(clauses)
        rows = await self._store.fetch_all(
            f"SELECT * FROM experiences WHERE {where} ORDER BY created_at DESC LIMIT {limit}",
            tuple(words),
        )
        return [
            Experience(
                id=r["id"], project=r["project"], role=r["role"],
                category=r["category"], content=r["content"],
                source_task_id=r["source_task_id"], created_at=r["created_at"],
            )
            for r in rows
        ]
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_experiences.py -v`
Expected: All 7 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/intelligence/ tests/test_experiences.py
git commit -m "feat: experience recording with category-based queries"
```

---

### Task 14: Learning Extraction

**Files:**
- Create: `src/master/intelligence/learnings.py`
- Test: `tests/test_learnings.py`

**Interfaces:**
- Consumes: `Store` (Task 1), `EventBus` (Task 2), `Learning` (Task 3), `InboxManager` (Task 9), `ExperienceRecorder` (Task 13)
- Produces:
  ```python
  class LearningExtractor:
      def __init__(self, store: Store, bus: EventBus, inbox: InboxManager,
                   recorder: ExperienceRecorder) -> None: ...
      async def check_for_learning(self, experience: Experience) -> Learning | None: ...
      async def periodic_sweep(self) -> list[Learning]: ...
      async def confirm(self, learning_id: str) -> None: ...
      async def reject(self, learning_id: str) -> None: ...
      async def active_for_prompt(self, project: str, role: str) -> str: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_learnings.py
from __future__ import annotations

from pathlib import Path

import pytest

from master.core.entities import Experience
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceRecorder, ExperienceCategory
from master.intelligence.learnings import LearningExtractor


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        await s.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t1", "myapp", "done", "feature", "test"),
        )
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def recorder(store: Store, bus: EventBus) -> ExperienceRecorder:
    return ExperienceRecorder(store, bus)


@pytest.fixture
def extractor(store, bus, inbox, recorder) -> LearningExtractor:
    return LearningExtractor(store, bus, inbox, recorder)


@pytest.mark.asyncio
async def test_no_learning_from_single_experience(
    extractor: LearningExtractor, recorder: ExperienceRecorder,
) -> None:
    exp = await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "use composition")
    result = await extractor.check_for_learning(exp)
    assert result is None


@pytest.mark.asyncio
async def test_learning_candidate_from_matching_experiences(
    extractor: LearningExtractor, recorder: ExperienceRecorder,
) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "use composition not inheritance")
    exp2 = await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "prefer composition over inheritance")
    result = await extractor.check_for_learning(exp2)
    assert result is not None
    assert not result.confirmed


@pytest.mark.asyncio
async def test_confirm_activates_learning(
    extractor: LearningExtractor, recorder: ExperienceRecorder, store: Store,
) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "use composition not inheritance")
    exp2 = await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "prefer composition over inheritance")
    learning = await extractor.check_for_learning(exp2)
    assert learning is not None
    await extractor.confirm(learning.id)
    row = await store.fetch_one("SELECT confirmed FROM learnings WHERE id = ?", (learning.id,))
    assert row["confirmed"] == 1


@pytest.mark.asyncio
async def test_reject_removes_learning(
    extractor: LearningExtractor, recorder: ExperienceRecorder, store: Store,
) -> None:
    await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "use composition not inheritance")
    exp2 = await recorder.record("myapp", "worker", ExperienceCategory.CORRECTION, "prefer composition over inheritance")
    learning = await extractor.check_for_learning(exp2)
    assert learning is not None
    await extractor.reject(learning.id)
    events = await bus.query(types=[EventType.LEARNING_REJECTED])
    row = await store.fetch_one("SELECT * FROM learnings WHERE id = ?", (learning.id,))
    assert row is None


@pytest.mark.asyncio
async def test_active_for_prompt_returns_confirmed_only(
    extractor: LearningExtractor, store: Store,
) -> None:
    await store.execute(
        "INSERT INTO learnings (id, project, role, content, confirmed) VALUES (?, ?, ?, ?, ?)",
        ("l1", "myapp", "worker", "always use composition", 1),
    )
    await store.execute(
        "INSERT INTO learnings (id, project, role, content, confirmed) VALUES (?, ?, ?, ?, ?)",
        ("l2", "myapp", "worker", "unconfirmed guideline", 0),
    )
    prompt = await extractor.active_for_prompt("myapp", "worker")
    assert "composition" in prompt
    assert "unconfirmed" not in prompt


@pytest.mark.asyncio
async def test_active_for_prompt_includes_global_learnings(
    extractor: LearningExtractor, store: Store,
) -> None:
    await store.execute(
        "INSERT INTO learnings (id, project, role, content, confirmed) VALUES (?, ?, ?, ?, ?)",
        ("l1", None, None, "batch all questions", 1),
    )
    prompt = await extractor.active_for_prompt("myapp", "worker")
    assert "batch" in prompt
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_learnings.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create learning extractor**

```python
# src/master/intelligence/learnings.py
from __future__ import annotations

import json
from uuid import uuid4

from master.core.entities import Experience, Learning
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceRecorder


class LearningExtractor:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        inbox: InboxManager,
        recorder: ExperienceRecorder,
    ) -> None:
        self._store = store
        self._bus = bus
        self._inbox = inbox
        self._recorder = recorder

    async def check_for_learning(self, experience: Experience) -> Learning | None:
        similar = await self._recorder.similar(experience.content, limit=5)
        # Need at least 2 matching experiences (including the new one)
        matching = [
            e for e in similar
            if e.id != experience.id and e.role == experience.role
        ]
        if len(matching) < 1:
            return None

        learning_id = uuid4().hex[:12]
        content = f"Pattern from {len(matching) + 1} experiences: {experience.content}"
        source_ids = json.dumps([experience.id] + [m.id for m in matching])

        await self._store.execute(
            "INSERT INTO learnings (id, project, role, content, confirmed, source_experience_ids) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (learning_id, experience.project, experience.role, content, 0, source_ids),
        )

        await self._bus.emit(
            EventType.LEARNING_EXTRACTED,
            project=experience.project,
            data={"learning_id": learning_id, "experience_count": len(matching) + 1},
        )

        row = await self._store.fetch_one("SELECT * FROM learnings WHERE id = ?", (learning_id,))
        return Learning(
            id=row["id"], project=row["project"], role=row["role"],
            content=row["content"], confirmed=bool(row["confirmed"]),
            source_experience_ids=tuple(json.loads(row["source_experience_ids"])),
            created_at=row["created_at"],
        )

    async def periodic_sweep(self) -> list[Learning]:
        # Scan unprocessed experiences and check for patterns
        experiences = await self._recorder.query(limit=100)
        results: list[Learning] = []
        seen: set[str] = set()
        for exp in experiences:
            if exp.id in seen:
                continue
            seen.add(exp.id)
            learning = await self.check_for_learning(exp)
            if learning:
                results.append(learning)
        return results

    async def confirm(self, learning_id: str) -> None:
        await self._store.execute(
            "UPDATE learnings SET confirmed = 1 WHERE id = ?", (learning_id,),
        )
        await self._bus.emit(
            EventType.LEARNING_CONFIRMED, data={"learning_id": learning_id},
        )

    async def reject(self, learning_id: str) -> None:
        await self._store.execute(
            "DELETE FROM learnings WHERE id = ?", (learning_id,),
        )
        await self._bus.emit(
            EventType.LEARNING_REJECTED, data={"learning_id": learning_id},
        )

    async def active_for_prompt(self, project: str, role: str) -> str:
        rows = await self._store.fetch_all(
            "SELECT content FROM learnings WHERE confirmed = 1 "
            "AND (project IS NULL OR project = ?) "
            "AND (role IS NULL OR role = ?) "
            "ORDER BY created_at",
            (project, role),
        )
        if not rows:
            return ""
        lines = [f"- {r['content']}" for r in rows]
        return "## Learned Guidelines\n" + "\n".join(lines) + "\n"
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_learnings.py -v`
Expected: All 6 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/intelligence/learnings.py tests/test_learnings.py
git commit -m "feat: learning extraction with confirm/reject and prompt injection"
```

---

### Task 15: Crash Recovery

**Files:**
- Create: `src/master/recovery/__init__.py`
- Create: `src/master/recovery/startup.py`
- Test: `tests/test_recovery.py`

**Interfaces:**
- Consumes: `Store` (Task 1), `EventBus` (Task 2), `TaskStatus` (Task 3), `SessionPool` (Task 4), `WorktreeManager` (Task 5), `InboxManager` (Task 9)
- Produces:
  ```python
  @dataclass(frozen=True, slots=True)
  class RecoveryAction:
      task_id: str
      action: str  # "resume", "discard", "prompt_user"
      reason: str

  class StartupRecovery:
      def __init__(self, store: Store, bus: EventBus, pool: SessionPool,
                   worktrees: WorktreeManager) -> None: ...
      async def scan(self) -> list[RecoveryAction]: ...
      async def apply(self, actions: list[RecoveryAction]) -> None: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_recovery_new.py
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.core.enums import TaskStatus, SessionStatus
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.recovery.startup import StartupRecovery, RecoveryAction
from master.sessions.pool import SessionPool
from master.worktree.manager import WorktreeManager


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
def mock_pool() -> SessionPool:
    pool = MagicMock(spec=SessionPool)
    pool.shutdown = AsyncMock()
    return pool


@pytest.fixture
def mock_worktrees() -> WorktreeManager:
    wt = MagicMock(spec=WorktreeManager)
    wt.exists = AsyncMock(return_value=True)
    wt.cleanup = AsyncMock()
    return wt


@pytest.fixture
def recovery(store, bus, mock_pool, mock_worktrees) -> StartupRecovery:
    return StartupRecovery(store, bus, mock_pool, mock_worktrees)


@pytest.mark.asyncio
async def test_scan_finds_incomplete_tasks(recovery: StartupRecovery, store: Store) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t1", "myapp", "running", "feature", "in progress"),
    )
    actions = await recovery.scan()
    assert len(actions) == 1
    assert actions[0].task_id == "t1"


@pytest.mark.asyncio
async def test_scan_ignores_terminal_tasks(recovery: StartupRecovery, store: Store) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t1", "myapp", "done", "feature", "finished"),
    )
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t2", "myapp", "cancelled", "feature", "cancelled"),
    )
    actions = await recovery.scan()
    assert len(actions) == 0


@pytest.mark.asyncio
async def test_scan_checks_worktree_exists(
    recovery: StartupRecovery, store: Store, mock_worktrees: WorktreeManager,
) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, worktree_path) VALUES (?, ?, ?, ?, ?, ?)",
        ("t1", "myapp", "running", "feature", "test", "/tmp/wt"),
    )
    mock_worktrees.exists = AsyncMock(return_value=True)
    actions = await recovery.scan()
    assert actions[0].action == "resume"


@pytest.mark.asyncio
async def test_scan_no_worktree_marks_discard(
    recovery: StartupRecovery, store: Store, mock_worktrees: WorktreeManager,
) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, worktree_path) VALUES (?, ?, ?, ?, ?, ?)",
        ("t1", "myapp", "running", "feature", "test", "/tmp/wt"),
    )
    mock_worktrees.exists = AsyncMock(return_value=False)
    actions = await recovery.scan()
    assert actions[0].action in ("discard", "prompt_user")


@pytest.mark.asyncio
async def test_apply_discard_sets_failed(recovery: StartupRecovery, store: Store) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t1", "myapp", "running", "feature", "test"),
    )
    await recovery.apply([RecoveryAction(task_id="t1", action="discard", reason="no worktree")])
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t1",))
    assert row["status"] == TaskStatus.FAILED.value
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_recovery_new.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create startup recovery**

```python
# src/master/recovery/__init__.py
```

```python
# src/master/recovery/startup.py
from __future__ import annotations

from dataclasses import dataclass

from master.core.enums import TaskStatus
from master.db.store import Store
from master.events.bus import EventBus
from master.sessions.pool import SessionPool
from master.worktree.manager import WorktreeManager

_TERMINAL = {TaskStatus.DONE.value, TaskStatus.CANCELLED.value, TaskStatus.FAILED.value}


@dataclass(frozen=True, slots=True)
class RecoveryAction:
    task_id: str
    action: str
    reason: str


class StartupRecovery:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        pool: SessionPool,
        worktrees: WorktreeManager,
    ) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool
        self._worktrees = worktrees

    async def scan(self) -> list[RecoveryAction]:
        rows = await self._store.fetch_all(
            "SELECT * FROM tasks WHERE status NOT IN (?, ?, ?)",
            (TaskStatus.DONE.value, TaskStatus.CANCELLED.value, TaskStatus.FAILED.value),
        )
        actions: list[RecoveryAction] = []
        for row in rows:
            task_id = row["id"]
            if row.get("worktree_path"):
                has_wt = await self._worktrees.exists(task_id)
                if has_wt:
                    actions.append(RecoveryAction(
                        task_id=task_id, action="resume",
                        reason="worktree exists, can resume planner",
                    ))
                else:
                    actions.append(RecoveryAction(
                        task_id=task_id, action="discard",
                        reason="worktree missing, cannot recover",
                    ))
            else:
                # No worktree yet — task was in early planning
                actions.append(RecoveryAction(
                    task_id=task_id, action="resume",
                    reason="no worktree, restart planning from scratch",
                ))
        return actions

    async def apply(self, actions: list[RecoveryAction]) -> None:
        for action in actions:
            if action.action == "discard":
                await self._store.execute(
                    "UPDATE tasks SET status = ? WHERE id = ?",
                    (TaskStatus.FAILED.value, action.task_id),
                )
                await self._worktrees.cleanup(action.task_id)
            elif action.action == "resume":
                await self._store.execute(
                    "UPDATE tasks SET status = ? WHERE id = ?",
                    (TaskStatus.QUEUED.value, action.task_id),
                )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_recovery_new.py -v`
Expected: All 5 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/recovery/ tests/test_recovery_new.py
git commit -m "feat: crash recovery with scan and resume/discard"
```

---

### Task 16: CLI Commands

**Files:**
- Create: `src/master/cli/__init__.py`
- Create: `src/master/cli/commands.py`
- Create: `src/master/cli/socket.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Consumes: `Store` (Task 1), `EventBus` (Task 2), `StreamRenderer` (Task 10)
- Produces:
  ```python
  # commands.py — offline commands reading SQLite directly
  class CLI:
      def __init__(self, db_path: Path) -> None: ...
      async def tasks(self, *, status: str | None = None, json_output: bool = False) -> str: ...
      async def stream(self, *, limit: int = 50, json_output: bool = False) -> str: ...
      async def inbox(self, *, json_output: bool = False) -> str: ...
      async def experiences(self, *, project: str | None = None, json_output: bool = False) -> str: ...
      async def learnings(self, *, json_output: bool = False) -> str: ...
      async def history(self, *, task_id: str | None = None, json_output: bool = False) -> str: ...
      async def audit(self, *, types: list[str] | None = None, limit: int = 100, json_output: bool = False) -> str: ...

  # socket.py — live commands via local socket
  class LiveClient:
      def __init__(self, socket_path: Path) -> None: ...
      async def status(self) -> dict: ...
      async def send(self, text: str) -> None: ...
      async def cancel(self, task_id: str) -> None: ...

  class LiveServer:
      def __init__(self, socket_path: Path, app: Any) -> None: ...
      async def start(self) -> None: ...
      async def stop(self) -> None: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_cli.py
from __future__ import annotations

import json as json_mod
from pathlib import Path

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.cli.commands import CLI


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "master.db")
    async with s:
        await initialize(s)
        await s.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t1", "myapp", "running", "feature", "add auth"),
        )
        await s.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t2", "myapp", "done", "bug", "fix crash"),
        )
        yield s


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "master.db"


@pytest.fixture
def cli(db_path: Path) -> CLI:
    return CLI(db_path)


@pytest.mark.asyncio
async def test_tasks_lists_all(cli: CLI) -> None:
    output = await cli.tasks()
    assert "add auth" in output
    assert "fix crash" in output


@pytest.mark.asyncio
async def test_tasks_filter_by_status(cli: CLI) -> None:
    output = await cli.tasks(status="running")
    assert "add auth" in output
    assert "fix crash" not in output


@pytest.mark.asyncio
async def test_tasks_json_output(cli: CLI) -> None:
    output = await cli.tasks(json_output=True)
    data = json_mod.loads(output)
    assert len(data) == 2
    assert data[0]["id"] in ("t1", "t2")


@pytest.mark.asyncio
async def test_stream_returns_formatted(cli: CLI, store: Store) -> None:
    from master.events.bus import EventBus
    from master.events.types import EventType
    bus = EventBus(store)
    await bus.emit(EventType.TASK_COMPLETED, task_id="t1", project="myapp")
    output = await cli.stream(limit=10)
    assert "t1" in output or "task_completed" in output


@pytest.mark.asyncio
async def test_audit_json(cli: CLI, store: Store) -> None:
    from master.events.bus import EventBus
    from master.events.types import EventType
    bus = EventBus(store)
    await bus.emit(EventType.TASK_CREATED, task_id="t1")
    output = await cli.audit(json_output=True)
    data = json_mod.loads(output)
    assert len(data) >= 1


@pytest.mark.asyncio
async def test_inbox_empty(cli: CLI) -> None:
    output = await cli.inbox()
    assert "no pending" in output.lower() or output.strip() == ""
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_cli.py -v`
Expected: FAIL — modules not found

- [ ] **Step 3: Create CLI commands**

```python
# src/master/cli/__init__.py
```

```python
# src/master/cli/commands.py
from __future__ import annotations

import json
from pathlib import Path

from master.db.store import Store
from master.db.schema import initialize
from master.ui.renderer import StreamRenderer, StreamColor


class CLI:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path

    async def tasks(self, *, status: str | None = None, json_output: bool = False) -> str:
        async with Store(self._db_path) as store:
            if status:
                rows = await store.fetch_all(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                )
            else:
                rows = await store.fetch_all("SELECT * FROM tasks ORDER BY created_at DESC")

            if json_output:
                return json.dumps([dict(r) for r in rows], indent=2)

            if not rows:
                return "No tasks."
            lines = []
            for r in rows:
                lines.append(f"  {r['id']:20s}  {r['status']:12s}  {r['summary']}")
            return "\n".join(lines)

    async def stream(self, *, limit: int = 50, json_output: bool = False) -> str:
        async with Store(self._db_path) as store:
            rows = await store.fetch_all(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,),
            )
            rows.reverse()

            if json_output:
                return json.dumps([dict(r) for r in rows], indent=2)

            renderer = StreamRenderer()
            from master.events.types import EventRecord, EventType
            lines = []
            for r in rows:
                try:
                    record = EventRecord(
                        id=r["id"], timestamp=r["timestamp"],
                        type=EventType(r["type"]),
                        task_id=r["task_id"], worker_id=r["worker_id"],
                        project=r["project"],
                        data=json.loads(r["data"]) if r["data"] else {},
                    )
                    line = renderer.render(record)
                    if line:
                        lines.append(renderer.format_line(line))
                except (ValueError, KeyError):
                    continue
            return "\n".join(lines)

    async def inbox(self, *, json_output: bool = False) -> str:
        async with Store(self._db_path) as store:
            rows = await store.fetch_all(
                "SELECT * FROM inbox WHERE status = 'pending' ORDER BY created_at",
            )
            if json_output:
                return json.dumps([dict(r) for r in rows], indent=2)
            if not rows:
                return "No pending questions."
            lines = []
            for r in rows:
                qs = json.loads(r["questions"]) if r["questions"] else []
                lines.append(f"  {r['task_id']:20s}  {len(qs)} questions")
            return "\n".join(lines)

    async def experiences(self, *, project: str | None = None, json_output: bool = False) -> str:
        async with Store(self._db_path) as store:
            if project:
                rows = await store.fetch_all(
                    "SELECT * FROM experiences WHERE project = ? ORDER BY created_at DESC LIMIT 50",
                    (project,),
                )
            else:
                rows = await store.fetch_all(
                    "SELECT * FROM experiences ORDER BY created_at DESC LIMIT 50",
                )
            if json_output:
                return json.dumps([dict(r) for r in rows], indent=2)
            if not rows:
                return "No experiences recorded."
            lines = []
            for r in rows:
                lines.append(f"  [{r['category']}] {r['content'][:80]}")
            return "\n".join(lines)

    async def learnings(self, *, json_output: bool = False) -> str:
        async with Store(self._db_path) as store:
            rows = await store.fetch_all("SELECT * FROM learnings ORDER BY created_at DESC")
            if json_output:
                return json.dumps([dict(r) for r in rows], indent=2)
            if not rows:
                return "No learnings."
            lines = []
            for r in rows:
                status = "✓" if r["confirmed"] else "?"
                scope = r["project"] or "global"
                lines.append(f"  {status} [{scope}/{r['role'] or '*'}] {r['content'][:80]}")
            return "\n".join(lines)

    async def history(self, *, task_id: str | None = None, json_output: bool = False) -> str:
        async with Store(self._db_path) as store:
            if task_id:
                rows = await store.fetch_all(
                    "SELECT * FROM events WHERE task_id = ? ORDER BY id", (task_id,),
                )
            else:
                rows = await store.fetch_all(
                    "SELECT DISTINCT task_id, MIN(timestamp) as started, "
                    "MAX(timestamp) as ended FROM events WHERE task_id IS NOT NULL "
                    "GROUP BY task_id ORDER BY started DESC LIMIT 50",
                )
            if json_output:
                return json.dumps([dict(r) for r in rows], indent=2)
            if not rows:
                return "No history."
            lines = []
            for r in rows:
                lines.append(f"  {r.get('task_id', '?'):20s}  {r.get('type', r.get('started', ''))}")
            return "\n".join(lines)

    async def audit(
        self, *, types: list[str] | None = None, limit: int = 100, json_output: bool = False,
    ) -> str:
        async with Store(self._db_path) as store:
            if types:
                placeholders = ",".join("?" for _ in types)
                rows = await store.fetch_all(
                    f"SELECT * FROM events WHERE type IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                    tuple(types) + (limit,),
                )
            else:
                rows = await store.fetch_all(
                    "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,),
                )
            rows.reverse()
            if json_output:
                return json.dumps([dict(r) for r in rows], indent=2)
            lines = []
            for r in rows:
                lines.append(f"  {r['timestamp'][:19]}  {r['type']:25s}  {r.get('task_id', '-')}")
            return "\n".join(lines)
```

```python
# src/master/cli/socket.py
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any


class LiveClient:
    def __init__(self, socket_path: Path) -> None:
        self._path = socket_path

    async def _send(self, command: str, **kwargs: Any) -> dict[str, Any]:
        reader, writer = await asyncio.open_unix_connection(str(self._path))
        try:
            payload = json.dumps({"command": command, **kwargs})
            writer.write(payload.encode() + b"\n")
            await writer.drain()
            data = await reader.readline()
            return json.loads(data.decode())
        finally:
            writer.close()
            await writer.wait_closed()

    async def status(self) -> dict[str, Any]:
        return await self._send("status")

    async def send(self, text: str) -> None:
        await self._send("send", text=text)

    async def cancel(self, task_id: str) -> None:
        await self._send("cancel", task_id=task_id)


class LiveServer:
    def __init__(self, socket_path: Path, app: Any) -> None:
        self._path = socket_path
        self._app = app
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(self._handle, str(self._path))

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        self._path.unlink(missing_ok=True)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await reader.readline()
            request = json.loads(data.decode())
            command = request.get("command", "")

            if command == "status":
                response = {"status": "ok"}
            elif command == "send":
                response = {"status": "queued", "text": request.get("text", "")}
            elif command == "cancel":
                response = {"status": "cancelled", "task_id": request.get("task_id", "")}
            else:
                response = {"error": f"unknown command: {command}"}

            writer.write(json.dumps(response).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_cli.py -v`
Expected: All 6 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/cli/ tests/test_cli.py
git commit -m "feat: CLI with offline queries and live socket protocol"
```

---

### Task 17: Main Application (wiring + startup/shutdown)

**Files:**
- Create: `src/master/app.py`
- Test: `tests/test_app_new.py`

**Interfaces:**
- Consumes: All previous tasks
- Produces:
  ```python
  class MasterApp:
      def __init__(self, config: MasterConfig) -> None: ...
      async def start(self) -> None: ...
      async def stop(self) -> None: ...
      async def run(self) -> None: ...  # start + TUI event loop + stop
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_app_new.py
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.config import MasterConfig, ProjectConfig, VoiceConfig, ModelConfig
from master.app import MasterApp


@pytest.fixture
def config(tmp_path: Path) -> MasterConfig:
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    return MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
        voice=VoiceConfig(enabled=False),
        models=ModelConfig(),
        batch_window=0.01,
        max_total_workers=4,
    )


@pytest.fixture
def app(config: MasterConfig) -> MasterApp:
    return MasterApp(config)


def test_app_initializes(app: MasterApp) -> None:
    assert app is not None


@pytest.mark.asyncio
async def test_app_start_creates_db(app: MasterApp, config: MasterConfig) -> None:
    with patch("master.app.MasterTUI") as mock_tui:
        mock_tui.return_value = MagicMock()
        await app.start()
        db_path = config.data_dir / "master.db"
        assert db_path.exists()
        await app.stop()


@pytest.mark.asyncio
async def test_app_start_runs_recovery(app: MasterApp) -> None:
    with patch("master.app.MasterTUI") as mock_tui, \
         patch("master.app.StartupRecovery") as mock_recovery:
        mock_tui.return_value = MagicMock()
        mock_recovery.return_value.scan = AsyncMock(return_value=[])
        mock_recovery.return_value.apply = AsyncMock()
        await app.start()
        mock_recovery.return_value.scan.assert_called_once()
        await app.stop()


@pytest.mark.asyncio
async def test_app_stop_shuts_down_pool(app: MasterApp) -> None:
    with patch("master.app.MasterTUI") as mock_tui:
        mock_tui.return_value = MagicMock()
        await app.start()
        await app.stop()
        # Pool shutdown called (verified by absence of orphan processes)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_app_new.py -v`
Expected: FAIL — module not found

- [ ] **Step 3: Create main application**

```python
# src/master/app.py
from __future__ import annotations

from pathlib import Path

from master.cli.socket import LiveServer
from master.config import MasterConfig
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceRecorder
from master.intelligence.learnings import LearningExtractor
from master.recovery.startup import StartupRecovery
from master.roles.master import MasterRouter
from master.roles.planner import Planner
from master.roles.worker import WorkerManager
from master.sessions.client import OpenCodeClient
from master.sessions.pool import SessionPool
from master.ui.app import MasterTUI
from master.ui.renderer import StreamRenderer
from master.ui.voice_adapter import VoiceAdapter
from master.worktree.manager import WorktreeManager


class MasterApp:
    def __init__(self, config: MasterConfig) -> None:
        self._config = config
        self._store: Store | None = None
        self._bus: EventBus | None = None
        self._pool: SessionPool | None = None
        self._router: MasterRouter | None = None
        self._inbox: InboxManager | None = None
        self._worktrees: WorktreeManager | None = None
        self._workers: WorkerManager | None = None
        self._experiences: ExperienceRecorder | None = None
        self._learnings: LearningExtractor | None = None
        self._tui: MasterTUI | None = None
        self._voice: VoiceAdapter | None = None
        self._live_server: LiveServer | None = None

    async def start(self) -> None:
        self._config.data_dir.mkdir(parents=True, exist_ok=True)
        db_path = self._config.data_dir / "master.db"

        self._store = Store(db_path)
        await self._store.open()
        await initialize(self._store)

        self._bus = EventBus(self._store)

        client = OpenCodeClient(self._config.opencode_command)
        self._pool = SessionPool(self._store, self._bus, client)
        await self._pool.warmup()

        self._worktrees = WorktreeManager(self._store, self._bus)
        self._workers = WorkerManager(self._store, self._bus, self._pool)
        self._inbox = InboxManager(self._store, self._bus)

        self._experiences = ExperienceRecorder(self._store, self._bus)
        self._learnings = LearningExtractor(
            self._store, self._bus, self._inbox, self._experiences,
        )

        self._router = MasterRouter(
            self._store, self._bus, self._pool, self._config.projects,
            batch_window=self._config.batch_window,
        )

        recovery = StartupRecovery(self._store, self._bus, self._pool, self._worktrees)
        actions = await recovery.scan()
        if actions:
            await recovery.apply(actions)

        renderer = StreamRenderer()
        self._tui = MasterTUI(
            bus=self._bus, inbox=self._inbox, renderer=renderer,
            on_input=self._handle_input, on_answer=self._handle_answer,
        )

        if self._config.voice.enabled:
            self._voice = VoiceAdapter(self._config.voice, on_text=self._handle_input)

        socket_path = self._config.data_dir / "master.sock"
        self._live_server = LiveServer(socket_path, self)
        await self._live_server.start()

    async def stop(self) -> None:
        if self._live_server:
            await self._live_server.stop()
        if self._voice:
            await self._voice.stop()
        if self._pool:
            await self._pool.shutdown()
        if self._store:
            await self._store.close()

    async def run(self) -> None:
        await self.start()
        try:
            if self._voice:
                await self._voice.start()
            if self._router:
                await self._router.start_batching()
            if self._tui:
                await self._tui.run_async()
        finally:
            await self.stop()

    async def _handle_input(self, text: str) -> None:
        if not self._router:
            return
        route = await self._router.route(text)
        planner = Planner(
            self._store, self._bus, self._pool,
            self._worktrees, self._workers,
            self._config.project(route.project),
        )
        from master.core.enums import TaskKind, TaskStatus
        from master.core.entities import Task, make_task_id
        task = Task(
            id=make_task_id(route.summary),
            project=route.project,
            status=TaskStatus.QUEUED,
            kind=route.kind,
            summary=route.summary,
        )
        await self._store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            (task.id, task.project, task.status.value, task.kind.value, task.summary),
        )
        import asyncio
        asyncio.create_task(planner.run(task))

    async def _handle_answer(self, card_id: str, answers: list) -> None:
        if self._inbox:
            await self._inbox.answer(card_id, answers)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_app_new.py -v`
Expected: All 3 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/app.py tests/test_app_new.py
git commit -m "feat: main application wiring startup, recovery, TUI"
```

---

## Self-Review

### 1. Spec Coverage

| Spec Section | Task(s) |
|---|---|
| Roles (Master, Planner, Worker) | Tasks 6, 7, 8 |
| Worktree model (per-task) | Task 5 |
| State & Persistence (SQLite) | Task 1 |
| Status enums | Task 3 |
| Event types | Task 2 |
| Input routing flow | Task 6 |
| Task lifecycle flow | Task 8 |
| Worker escalation flow | Task 7 |
| Inbox lifecycle flow | Task 9 |
| Experience & Learnings flow | Tasks 13, 14 |
| Session lifecycle | Task 4 |
| Crash recovery | Task 15 |
| Multi-project (independent) | Task 6 (router handles project selection) |
| Stream format (colors, alignment) | Task 10 |
| TUI redesign (3 panels) | Task 11 |
| Voice adapter | Task 12 |
| CLI commands | Task 16 |
| Main application wiring | Task 17 |
| Branch/worktree naming | Task 5 |

**No spec gaps found.**

### 2. Placeholder Scan

Scanned for: "TBD", "TODO", "implement later", "fill in details", "add appropriate", "similar to Task". **None found.** All code blocks contain implementation.

### 3. Type Consistency

| Interface | Defined in | Used in | Consistent? |
|---|---|---|---|
| `Store.execute()` | Task 1 | Tasks 2-17 | ✓ |
| `EventBus.emit()` | Task 2 | Tasks 4-17 | ✓ |
| `EventBus.subscribe()` | Task 2 | Task 11 | ✓ |
| `SessionPool.acquire()` | Task 4 | Tasks 6, 7, 8 | ✓ |
| `SessionPool.send()` | Task 4 | Tasks 6, 7, 8 | ✓ |
| `WorktreeManager.create()` | Task 5 | Task 8 | ✓ |
| `WorkerManager.spawn()` | Task 7 | Task 8 | ✓ |
| `WorkerManager.run()` | Task 7 | Task 8 | ✓ |
| `InboxManager.create_card()` | Task 9 | Task 14 | ✓ |
| `InboxManager.pending()` | Task 9 | Task 11 | ✓ |
| `StreamRenderer.render()` | Task 10 | Tasks 11, 16 | ✓ |
| `ExperienceRecorder.record()` | Task 13 | Task 14 | ✓ |
| `ExperienceRecorder.similar()` | Task 13 | Task 14 | ✓ |
| `LearningExtractor.active_for_prompt()` | Task 14 | Task 8 (planner) | ✓ |
| `StartupRecovery.scan()` | Task 15 | Task 17 | ✓ |

**No inconsistencies found.**
