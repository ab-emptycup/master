"""Tests for the raw Anthropic API backend.

All tests mock the SDK client — no network or API calls.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.sessions.backend import AgentBackend


def _fake_response(text="response", input_tokens=100, output_tokens=50):
    resp = MagicMock()
    resp.content = [MagicMock(type="text", text=text)]
    resp.stop_reason = "end_turn"
    resp.usage = MagicMock(input_tokens=input_tokens, output_tokens=output_tokens)
    return resp


def test_anthropic_backend_is_agent_backend() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend
    backend = AnthropicAPIBackend()
    assert isinstance(backend, AgentBackend)


@pytest.mark.asyncio
async def test_create_session_returns_unique_ids() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend
    backend = AnthropicAPIBackend()
    s1 = await backend.create_session()
    s2 = await backend.create_session()
    assert s1 != s2
    assert s1.startswith("ant-")


@pytest.mark.asyncio
async def test_create_session_stores_model() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend
    backend = AnthropicAPIBackend()
    sid = await backend.create_session(model="claude-sonnet-5")
    assert backend._sessions[sid].model == "claude-sonnet-5"


@pytest.mark.asyncio
async def test_send_calls_messages_create() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=_fake_response("hello"))

    backend = AnthropicAPIBackend(client=mock_client)
    sid = await backend.create_session(model="claude-sonnet-5")
    result = await backend.send(sid, "say hi")

    assert result == "hello"
    mock_client.messages.create.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_passes_system_prompt() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=_fake_response())

    backend = AnthropicAPIBackend(client=mock_client)
    sid = await backend.create_session()
    await backend.send(sid, "classify", system="You are a router.")

    call_kwargs = mock_client.messages.create.call_args.kwargs
    assert call_kwargs["system"] == "You are a router."


@pytest.mark.asyncio
async def test_send_passes_model() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=_fake_response())

    backend = AnthropicAPIBackend(client=mock_client)
    sid = await backend.create_session(model="claude-sonnet-5")
    await backend.send(sid, "work")

    call_kwargs = mock_client.messages.create.call_args.kwargs
    assert call_kwargs["model"] == "claude-sonnet-5"


@pytest.mark.asyncio
async def test_send_tracks_tokens() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(
        return_value=_fake_response(input_tokens=500, output_tokens=200)
    )

    backend = AnthropicAPIBackend(client=mock_client)
    sid = await backend.create_session()
    await backend.send(sid, "work")

    assert await backend.get_input_tokens(sid) == 500
    assert await backend.get_output_tokens(sid) == 200


@pytest.mark.asyncio
async def test_send_accumulates_tokens() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(
        side_effect=[
            _fake_response(input_tokens=100, output_tokens=50),
            _fake_response(input_tokens=200, output_tokens=80),
        ]
    )

    backend = AnthropicAPIBackend(client=mock_client)
    sid = await backend.create_session()
    await backend.send(sid, "first")
    await backend.send(sid, "second")

    assert await backend.get_input_tokens(sid) == 300
    assert await backend.get_output_tokens(sid) == 130


@pytest.mark.asyncio
async def test_send_raises_on_unknown_session() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend
    backend = AnthropicAPIBackend()
    with pytest.raises(KeyError):
        await backend.send("nonexistent", "hello")


@pytest.mark.asyncio
async def test_close_and_shutdown() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend
    backend = AnthropicAPIBackend()
    s1 = await backend.create_session()
    s2 = await backend.create_session()

    await backend.close_session(s1)
    assert s1 not in backend._sessions

    await backend.shutdown()
    assert len(backend._sessions) == 0


@pytest.mark.asyncio
async def test_close_unknown_is_noop() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend
    backend = AnthropicAPIBackend()
    await backend.close_session("nonexistent")


@pytest.mark.asyncio
async def test_default_model_is_sonnet() -> None:
    from master.sessions.anthropic_api import AnthropicAPIBackend

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=_fake_response())

    backend = AnthropicAPIBackend(client=mock_client)
    sid = await backend.create_session()
    await backend.send(sid, "work")

    call_kwargs = mock_client.messages.create.call_args.kwargs
    assert call_kwargs["model"] == "claude-sonnet-5"


def test_config_accepts_anthropic_api_backend(tmp_path: Path) -> None:
    from master.config import MasterConfig

    path = tmp_path / "master.toml"
    path.write_text(
        f"""[master]
opencode_command = "true"

[backends]
router = "anthropic-api"

[[projects]]
name = "alpha"
path = "{tmp_path}"
""",
        encoding="utf-8",
    )
    config = MasterConfig.load(path)
    assert config.backends.router == "anthropic-api"


def test_factory_creates_anthropic_api_backend() -> None:
    from master.sessions.factory import create_backend
    from master.sessions.anthropic_api import AnthropicAPIBackend

    backend = create_backend("anthropic-api")
    assert isinstance(backend, AnthropicAPIBackend)
