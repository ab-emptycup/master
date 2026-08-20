"""Live routing e2e tests — start the app, send messages, verify outcomes.

These tests run the actual MasterApp with mocked LLM backends to verify
the full pipeline: input → router → task/answer → events.
No real LLM calls — the Anthropic API client is mocked.
"""
from __future__ import annotations

import asyncio
import json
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
from master.core.entities import Task
from master.core.enums import TaskStatus
from master.events.types import EventType
from master.db.schema import initialize
from master.db.store import Store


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
        models=ModelConfig(router="claude-sonnet-5"),
        backends=BackendConfig(
            router="claude", planner="claude", worker="claude",
        ),
        opencode_command="true",
    )


def _mock_anthropic_response(text: str):
    """Create a mock Anthropic API response."""
    resp = MagicMock()
    block = MagicMock()
    block.type = "text"
    block.text = text
    resp.content = [block]
    resp.usage = MagicMock(input_tokens=100, output_tokens=50)
    resp.stop_reason = "end_turn"
    return resp


def _enqueue_input(config: MasterConfig, text: str) -> Path:
    """Simulate `master send` — write input to inbox directory."""
    from uuid import uuid4
    inbox = config.data_dir / "state" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    identifier = uuid4().hex
    destination = inbox / f"{identifier}.json"
    destination.write_text(json.dumps({"text": text}) + "\n", encoding="utf-8")
    return destination


@pytest.mark.asyncio
async def test_answer_route_produces_stream_event(tmp_path: Path):
    """Send a question, router returns answer, verify MASTER_ANSWER event."""
    config = _make_config(tmp_path)

    answer_json = json.dumps({
        "items": [{"action": "answer", "answer": "The queue is empty right now."}],
    })

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(
        return_value=_mock_anthropic_response(answer_json),
    )

    app = MasterApp(config)

    with (
        patch("master.app.MasterTUI") as mock_tui_cls,
        patch("master.app.LiveServer") as mock_live_cls,
        patch("master.app.create_routing_backend") as mock_create_backend,
    ):
        mock_create_backend.return_value = MagicMock()
        tui = MagicMock()
        tui.is_running = True
        mock_tui_cls.return_value = tui
        mock_live_cls.return_value = AsyncMock()

        await app.start()
        try:
            # Inject the mock API client into the router
            app._router._api_client = mock_client
            app._router._pool = None  # force API path

            # Send input
            await app._handle_input("what's in the queue?")

            # Verify answer event was emitted
            events = await app._bus.query(types=[EventType.MASTER_ANSWER])
            assert len(events) >= 1
            assert "queue is empty" in events[0].data.get("answer", "")
        finally:
            await app.stop()



@pytest.mark.asyncio
async def test_clarify_route_emits_clarify_event(tmp_path: Path):
    """Send ambiguous input, router asks for clarification."""
    config = _make_config(tmp_path)

    clarify_json = json.dumps({
        "items": [{"action": "clarify", "question": "Which project?"}],
    })

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(
        return_value=_mock_anthropic_response(clarify_json),
    )

    app = MasterApp(config)

    with (
        patch("master.app.MasterTUI") as mock_tui_cls,
        patch("master.app.LiveServer") as mock_live_cls,
        patch("master.app.create_routing_backend") as mock_create_backend,
    ):
        mock_create_backend.return_value = MagicMock()
        tui = MagicMock()
        tui.is_running = True
        mock_tui_cls.return_value = tui
        mock_live_cls.return_value = AsyncMock()

        await app.start()
        try:
            app._router._api_client = mock_client
            app._router._pool = None

            await app._handle_input("do something")

            events = await app._bus.query(types=[EventType.MASTER_CLARIFY])
            assert len(events) >= 1
            assert "Which project" in events[0].data.get("question", "")
        finally:
            await app.stop()


@pytest.mark.asyncio
async def test_master_send_queues_input(tmp_path: Path):
    """Verify _enqueue_input writes to the inbox directory."""
    config = _make_config(tmp_path)
    path = _enqueue_input(config, "hello from master send")

    assert path.exists()
    data = json.loads(path.read_text())
    assert data["text"] == "hello from master send"
