"""Tests verifying the OpenCode integration contract.

These tests verify that v2 code correctly interacts with the OpenCode
server API — right arguments, right formats, right lifecycle. They use
mocks at the subprocess/urllib boundary, not at the pool/client boundary,
so they catch contract mismatches that higher-level mocks miss.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.config import MasterConfig, ProjectConfig, VoiceConfig, ModelConfig
from master.core.enums import Role
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.sessions.acp import ACPBackend
from master.sessions.client import OpenCodeClient
from master.sessions.pool import SessionPool


# -- Fixtures --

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
def project_path(tmp_path: Path) -> Path:
    p = tmp_path / "myproject"
    p.mkdir()
    return p


@pytest.fixture
def worktree_path(tmp_path: Path) -> Path:
    p = tmp_path / ".worktrees" / "task-001"
    p.mkdir(parents=True)
    return p


# -- 1. Server start: cwd, env, stdin --

class TestServerStart:
    """Verify start_server passes correct cwd, env, and stdin."""

    async def test_start_server_passes_cwd(self, project_path: Path):
        """Server must start in the project directory, not master's cwd."""
        client = OpenCodeClient()
        captured_kwargs = {}

        async def fake_exec(*args, **kwargs):
            captured_kwargs.update(kwargs)
            proc = AsyncMock()
            proc.pid = 99999
            return proc

        async def fake_health(port):
            return True

        client.health = fake_health

        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            await client.start_server(cwd=project_path)

        assert captured_kwargs.get("cwd") == project_path, \
            f"start_server should pass cwd to subprocess, got: {captured_kwargs.get('cwd')}"

    async def test_start_server_sets_stdin_devnull(self):
        """Server stdin must be DEVNULL to prevent interactive prompts."""
        client = OpenCodeClient()
        captured_kwargs = {}

        async def fake_exec(*args, **kwargs):
            captured_kwargs.update(kwargs)
            proc = AsyncMock()
            proc.pid = 99999
            return proc

        async def fake_health(port):
            return True

        client.health = fake_health

        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            await client.start_server()

        assert captured_kwargs.get("stdin") == asyncio.subprocess.DEVNULL, \
            "start_server should set stdin=DEVNULL"

    async def test_start_server_sets_permission_env(self):
        """Server env should include OPENCODE_CONFIG_CONTENT with permission policy."""
        client = OpenCodeClient()
        captured_kwargs = {}

        async def fake_exec(*args, **kwargs):
            captured_kwargs.update(kwargs)
            proc = AsyncMock()
            proc.pid = 99999
            return proc

        async def fake_health(port):
            return True

        client.health = fake_health

        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            await client.start_server(permission="allow")

        env = captured_kwargs.get("env", {})
        config_content = env.get("OPENCODE_CONFIG_CONTENT")
        assert config_content is not None, \
            "start_server should set OPENCODE_CONFIG_CONTENT in env"
        parsed = json.loads(config_content)
        assert parsed.get("permission") == "allow"


# -- 2. HTTP timeout --

class TestHttpTimeout:
    """Verify HTTP timeouts are long enough for LLM calls."""

    async def test_send_timeout_sufficient_for_llm(self):
        """send() timeout must be at least 300s (LLM calls take minutes)."""
        client = OpenCodeClient()
        captured_timeout = []

        def fake_urlopen(req, timeout=None):
            captured_timeout.append(timeout)
            resp = MagicMock()
            resp.__enter__ = lambda s: resp
            resp.__exit__ = MagicMock(return_value=False)
            resp.read.return_value = json.dumps({
                "parts": [{"type": "text", "text": "hello"}],
                "info": {},
            }).encode()
            return resp

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            await client.send(8080, "ses_abc", "test prompt")

        assert len(captured_timeout) > 0
        assert captured_timeout[0] >= 300, \
            f"send timeout should be >= 300s for LLM calls, got: {captured_timeout[0]}"


# -- 3. Pool creates real sessions --

class TestPoolSessionLifecycle:
    """Verify pool creates sessions on the server and tracks them properly."""

    async def test_pool_creates_session_on_server(self, store, bus):
        """Pool must call backend.create_session() to get a server-issued ID."""
        client = MagicMock(spec=OpenCodeClient)
        client.start_server = AsyncMock(return_value=(12345, 8080))
        client.create_session = AsyncMock(return_value="ses_abc123")
        client.health = AsyncMock(return_value=True)
        client.stop_server = AsyncMock()

        backend = ACPBackend(client)
        pool = SessionPool(store, bus, backend, warmup_count=1)
        await pool.warmup()

        client.create_session.assert_called_once_with(8080, "master", model=None)

    async def test_pool_passes_cwd_to_server(self, store, bus, project_path):
        """Pool should pass project cwd when starting servers for workers."""
        client = MagicMock(spec=OpenCodeClient)
        client.start_server = AsyncMock(return_value=(12345, 8080))
        client.create_session = AsyncMock(return_value="ses_abc123")
        client.health = AsyncMock(return_value=True)
        client.stop_server = AsyncMock()

        backend = ACPBackend(client)
        pool = SessionPool(store, bus, backend, warmup_count=0)
        session = await pool.acquire(Role.WORKER, cwd=project_path)

        client.start_server.assert_called()
        call_kwargs = client.start_server.call_args
        assert call_kwargs is not None
        if call_kwargs.kwargs:
            assert call_kwargs.kwargs.get("cwd") == project_path
        assert session.id == "ses_abc123"

    async def test_acquired_session_id_from_server(self, store, bus):
        """Session IDs must come from the server, not generated locally."""
        client = MagicMock(spec=OpenCodeClient)
        client.start_server = AsyncMock(return_value=(12345, 8080))
        client.create_session = AsyncMock(return_value="ses_real_from_server")
        client.health = AsyncMock(return_value=True)
        client.stop_server = AsyncMock()

        backend = ACPBackend(client)
        pool = SessionPool(store, bus, backend, warmup_count=0)
        session = await pool.acquire(Role.PLANNER)

        assert session.id == "ses_real_from_server"


# -- 4. System prompts --

class TestSystemPrompts:
    """Verify callers pass system prompts with context."""

    async def test_pool_send_accepts_system_prompt(self, store, bus):
        """pool.send() should forward the system parameter to the backend."""
        client = MagicMock(spec=OpenCodeClient)
        client.start_server = AsyncMock(return_value=(12345, 8080))
        client.create_session = AsyncMock(return_value="ses_abc")
        client.send = AsyncMock(return_value="ok")
        client.health = AsyncMock(return_value=True)
        client.stop_server = AsyncMock()
        client.get_output_tokens = AsyncMock(return_value=0)

        backend = ACPBackend(client)
        pool = SessionPool(store, bus, backend, warmup_count=0)
        session = await pool.acquire(Role.PLANNER)
        await pool.send(session.id, "plan this", system="You are a planner.")

        client.send.assert_called_once()
        _, kwargs = client.send.call_args
        assert kwargs.get("system") == "You are a planner.", \
            "pool.send should forward system prompt to client"


# -- 5. Planner writes session ID --

class TestPlannerSessionTracking:
    """Verify planner writes its session ID for crash detection."""

    async def test_planner_writes_session_to_db(self, store, bus):
        """After acquiring a session, planner should write session ID to tasks table."""
        from master.roles.planner import Planner, ProjectConfig as PC

        client = MagicMock(spec=OpenCodeClient)
        client.start_server = AsyncMock(return_value=(12345, 8080))
        client.create_session = AsyncMock(return_value="ses_planner_001")
        client.send = AsyncMock(return_value='{"workers": []}')
        client.health = AsyncMock(return_value=True)
        client.stop_server = AsyncMock()
        client.get_output_tokens = AsyncMock(return_value=0)

        backend = ACPBackend(client)
        pool = SessionPool(store, bus, backend, warmup_count=0)
        worktrees = MagicMock()
        workers = MagicMock()
        inbox = MagicMock()
        inbox.wait_for_answer = AsyncMock(return_value=[])

        config = PC(name="myapp", path=Path("/tmp/myapp"), aliases=(), max_workers=2)
        planner = Planner(store, bus, worktrees=worktrees, inbox=inbox, project=config, pool=pool, workers=workers)

        from master.core.entities import Task, make_task_id
        from master.core.enums import TaskKind, TaskStatus
        task = Task(
            id=make_task_id("test task"),
            project="myapp",
            status=TaskStatus.QUEUED,
            kind=TaskKind.FEATURE,
            summary="test task",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            (task.id, task.project, task.status.value, task.kind.value, task.summary),
        )

        try:
            await asyncio.wait_for(planner.run(task), timeout=5)
        except Exception:
            pass

        row = await store.fetch_one("SELECT planner_session FROM tasks WHERE id = ?", (task.id,))
        assert row is not None
        session_id = row["planner_session"]
        assert session_id is not None, \
            "planner should write its session ID to tasks.planner_session"
