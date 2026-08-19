"""Tests that config.backends actually selects the right backend.

These catch the bug: config says 'claude' but app uses ACPBackend.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from master.config import BackendConfig
from master.sessions.backend import AgentBackend


def test_create_backend_returns_acp_for_acp() -> None:
    from master.sessions.factory import create_backend

    backend = create_backend("acp", opencode_command="true")
    from master.sessions.acp import ACPBackend
    assert isinstance(backend, ACPBackend)


def test_create_backend_returns_claude_for_claude() -> None:
    from master.sessions.factory import create_backend

    backend = create_backend("claude")
    from master.sessions.claude_agent import ClaudeAgentBackend
    assert isinstance(backend, ClaudeAgentBackend)


def test_create_backend_returns_openai_for_openai_agents() -> None:
    from master.sessions.factory import create_backend

    backend = create_backend("openai-agents")
    from master.sessions.openai_agents import OpenAIAgentsBackend
    assert isinstance(backend, OpenAIAgentsBackend)


def test_create_backend_raises_on_unknown() -> None:
    from master.sessions.factory import create_backend

    with pytest.raises(ValueError, match="unknown backend"):
        create_backend("not-a-backend")


def test_routing_backend_routes_by_role() -> None:
    from master.sessions.factory import create_routing_backend

    config = BackendConfig(
        router="claude",
        planner="claude",
        worker="acp",
        researcher="claude",
    )
    backend = create_routing_backend(config, opencode_command="true")

    from master.sessions.factory import RoutingBackend
    assert isinstance(backend, RoutingBackend)


@pytest.mark.asyncio
async def test_routing_backend_create_session_uses_correct_backend() -> None:
    from master.sessions.factory import RoutingBackend

    claude_backend = MagicMock(spec=AgentBackend)
    claude_backend.create_session = AsyncMock(return_value="claude-001")
    claude_backend.send = AsyncMock(return_value="response")
    claude_backend.abort = AsyncMock()
    claude_backend.close_session = AsyncMock()
    claude_backend.get_output_tokens = AsyncMock(return_value=0)
    claude_backend.shutdown = AsyncMock()

    acp_backend = MagicMock(spec=AgentBackend)
    acp_backend.create_session = AsyncMock(return_value="acp-001")
    acp_backend.send = AsyncMock(return_value="acp response")
    acp_backend.abort = AsyncMock()
    acp_backend.close_session = AsyncMock()
    acp_backend.get_output_tokens = AsyncMock(return_value=0)
    acp_backend.shutdown = AsyncMock()

    role_map = {
        "master": "claude",
        "planner": "claude",
        "worker": "acp",
        "researcher": "claude",
    }
    routing = RoutingBackend(
        backends={"claude": claude_backend, "acp": acp_backend},
        role_map=role_map,
    )

    # Worker should go to ACP
    sid = await routing.create_session(role="worker")
    assert sid == "acp-001"
    acp_backend.create_session.assert_awaited_once()

    # Planner should go to Claude
    sid2 = await routing.create_session(role="planner")
    assert sid2 == "claude-001"
    claude_backend.create_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_routing_backend_send_routes_to_correct_backend() -> None:
    from master.sessions.factory import RoutingBackend

    claude_backend = MagicMock(spec=AgentBackend)
    claude_backend.create_session = AsyncMock(return_value="claude-001")
    claude_backend.send = AsyncMock(return_value="claude says hi")
    claude_backend.abort = AsyncMock()
    claude_backend.close_session = AsyncMock()
    claude_backend.get_output_tokens = AsyncMock(return_value=0)
    claude_backend.shutdown = AsyncMock()

    routing = RoutingBackend(
        backends={"claude": claude_backend},
        role_map={"planner": "claude"},
    )

    await routing.create_session(role="planner")
    result = await routing.send("claude-001", "plan this")
    assert result == "claude says hi"
    claude_backend.send.assert_awaited_once_with("claude-001", "plan this", system=None)


@pytest.mark.asyncio
async def test_routing_backend_shutdown_shuts_all() -> None:
    from master.sessions.factory import RoutingBackend

    b1 = MagicMock(spec=AgentBackend)
    b1.shutdown = AsyncMock()
    b2 = MagicMock(spec=AgentBackend)
    b2.shutdown = AsyncMock()

    routing = RoutingBackend(
        backends={"claude": b1, "acp": b2},
        role_map={},
    )
    await routing.shutdown()

    b1.shutdown.assert_awaited_once()
    b2.shutdown.assert_awaited_once()


def test_all_same_backend_returns_single_backend() -> None:
    """When all roles use the same backend, no routing wrapper needed."""
    from master.sessions.factory import create_routing_backend

    config = BackendConfig(
        router="claude",
        planner="claude",
        worker="claude",
        researcher="claude",
    )
    backend = create_routing_backend(config)

    from master.sessions.claude_agent import ClaudeAgentBackend
    assert isinstance(backend, ClaudeAgentBackend)
