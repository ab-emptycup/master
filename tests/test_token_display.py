"""Tests for token display behavior: input tokens while active, output when done."""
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


async def test_tasks_table_has_input_tokens_column(store: Store) -> None:
    """Schema includes input_tokens column on tasks table."""
    row = await store.fetch_one("PRAGMA table_info(tasks)")
    cols = [r["name"] for r in await store.fetch_all("PRAGMA table_info(tasks)")]
    assert "input_tokens" in cols
    assert "output_tokens" in cols


async def test_send_tracks_input_tokens(
    store: Store, bus: EventBus, mock_backend: AgentBackend,
) -> None:
    """Pool should track input_tokens delta after each send."""
    mock_backend.get_input_tokens = AsyncMock(side_effect=[0, 500])
    mock_backend.get_output_tokens = AsyncMock(side_effect=[0, 100])

    pool = SessionPool(store, bus, mock_backend, warmup_count=0)

    # Create a task first
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary) "
        "VALUES (?, ?, ?, ?)",
        ("t1", "proj", "running", "test task"),
    )

    session = await pool.acquire(Role.WORKER, task_id="t1")
    await pool.send(session.id, "do work")

    row = await store.fetch_one("SELECT input_tokens, output_tokens FROM tasks WHERE id = 't1'")
    assert row["input_tokens"] == 500


# --- queue rendering ---


def _render(**row):
    from master.app import MasterApp

    base = {
        "status": "running", "kind": "feature", "summary": "a task",
        "active_workers": 0, "input_tokens": 0, "output_tokens": 0,
    }
    app = MasterApp.__new__(MasterApp)
    return MasterApp._render_task_line(app, {**base, **row}).plain


def test_active_task_shows_input_plus_output() -> None:
    assert _render(input_tokens=12_000, output_tokens=3_000).endswith(" [15.0K]")


def test_finished_task_shows_input_plus_output() -> None:
    """Terminal rows must not silently drop the input side."""
    assert _render(
        status="done", input_tokens=12_000, output_tokens=3_000,
    ).endswith(" [15.0K]")


def test_zero_tokens_renders_no_suffix() -> None:
    assert _render().endswith("a task")
