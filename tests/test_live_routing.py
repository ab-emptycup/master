"""Live routing e2e tests — real API calls through the full pipeline.

These tests start MasterApp, send real input, hit the actual Anthropic API,
and verify the router produces correct events. Requires ant auth login.

Marked as integration — skipped unless RUN_INTEGRATION=1.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.app import MasterApp
from master.config import (
    BackendConfig,
    MasterConfig,
    ModelConfig,
    ProjectConfig,
    VoiceConfig,
)
from master.events.types import EventType

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_INTEGRATION"),
    reason="set RUN_INTEGRATION=1 to run live API tests",
)


def _make_config(tmp_path: Path) -> MasterConfig:
    project_dir = tmp_path / "myproject"
    project_dir.mkdir()
    return MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(
            ProjectConfig(name="myproject", path=project_dir),
        ),
        voice=VoiceConfig(),
        models=ModelConfig(router="claude-haiku-4-5"),
        backends=BackendConfig(
            router="claude", planner="claude", worker="claude",
        ),
        opencode_command="true",
    )


async def _start_app(config):
    """Start MasterApp with mocked TUI/LiveServer but real router."""
    app = MasterApp(config)
    tui = MagicMock()
    tui.is_running = True

    with (
        patch("master.app.MasterTUI", return_value=tui),
        patch("master.app.LiveServer", return_value=AsyncMock()),
        patch("master.app.create_routing_backend", return_value=MagicMock()),
    ):
        await app.start()
        app._router._pool = None

    return app


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_answer_route(tmp_path: Path):
    """Send a simple question, verify the router answers it."""
    config = _make_config(tmp_path)
    app = await _start_app(config)

    try:
        await app._handle_input("what is 2 + 2?")

        events = await app._bus.query(types=[EventType.MASTER_ANSWER])
        assert len(events) >= 1, "expected a MASTER_ANSWER event"
        answer = events[0].data.get("answer", "")
        assert "4" in answer, f"expected '4' in answer, got: {answer}"
    finally:
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_task_route(tmp_path: Path):
    """Send a task request, verify a task is created in the DB."""
    config = _make_config(tmp_path)
    app = await _start_app(config)

    try:
        with patch("master.roles.planner.create_adapter") as mock_factory:
            from master.adapters.base import ImplementResult, PlanResult, ReviewResult
            mock_adapter = AsyncMock()
            mock_adapter.plan = AsyncMock(return_value=PlanResult(summary="planned"))
            mock_adapter.implement = AsyncMock(return_value=ImplementResult(
                success=True, summary="done", files_changed=[],
            ))
            mock_adapter.review = AsyncMock(return_value=ReviewResult(approved=True))
            mock_adapter.shutdown = AsyncMock()
            mock_factory.return_value = mock_adapter

            await app._handle_input("myproject: add a hello world function")
            await asyncio.sleep(0.5)

        rows = await app._store.fetch_all("SELECT * FROM tasks")
        assert len(rows) >= 1, "expected at least one task"
        assert any(
            "hello" in r["summary"].lower() for r in rows
        ), f"got: {[r['summary'] for r in rows]}"
    finally:
        for t in list(app._planner_tasks):
            t.cancel()
        await asyncio.sleep(0.1)
        await app.stop()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_explore_scope(tmp_path: Path):
    """Send an explore request, verify scope contains 'explore'."""
    config = _make_config(tmp_path)
    app = await _start_app(config)

    try:
        with patch("master.roles.planner.create_adapter") as mock_factory:
            from master.adapters.base import ExploreResult
            mock_adapter = AsyncMock()
            mock_adapter.explore = AsyncMock(
                return_value=ExploreResult(summary="explored"),
            )
            mock_adapter.shutdown = AsyncMock()
            mock_factory.return_value = mock_adapter

            await app._handle_input(
                "myproject: explore how the config loading works"
            )
            await asyncio.sleep(0.5)

        rows = await app._store.fetch_all("SELECT * FROM tasks")
        assert len(rows) >= 1, "expected a task"
        scope = rows[0].get("scope", "")
        assert "explore" in scope, f"expected 'explore' in scope, got: {scope}"
    finally:
        for t in list(app._planner_tasks):
            t.cancel()
        await asyncio.sleep(0.1)
        await app.stop()
