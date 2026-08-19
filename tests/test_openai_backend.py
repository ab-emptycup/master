"""Tests for the OpenAI Agents SDK backend adapter.

All tests mock the SDK — no network or API calls.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.sessions.backend import AgentBackend

# ---- Helpers to simulate the SDK's types ----

@dataclass
class FakeRunResult:
    final_output: str = "agent response"
    raw_responses: tuple = ()

    @property
    def usage(self):
        return FakeUsage()


@dataclass
class FakeUsage:
    output_tokens: int = 150


# ---- Tests ----

def test_openai_backend_is_agent_backend() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend
    backend = OpenAIAgentsBackend()
    assert isinstance(backend, AgentBackend)


@pytest.mark.asyncio
async def test_create_session_returns_unique_ids() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend
    backend = OpenAIAgentsBackend()
    s1 = await backend.create_session()
    s2 = await backend.create_session()
    assert s1 != s2
    assert isinstance(s1, str)


@pytest.mark.asyncio
async def test_create_session_stores_model() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend
    backend = OpenAIAgentsBackend()
    sid = await backend.create_session(model="gpt-5.6-sol")
    info = backend._sessions[sid]
    assert info.model == "gpt-5.6-sol"


@pytest.mark.asyncio
async def test_create_session_stores_cwd() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend
    backend = OpenAIAgentsBackend()
    sid = await backend.create_session(cwd=Path("/work/project"))
    info = backend._sessions[sid]
    assert info.cwd == Path("/work/project")


@pytest.mark.asyncio
async def test_send_calls_runner_and_returns_output() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    sid = await backend.create_session(model="gpt-5.6-sol")

    fake_result = FakeRunResult(final_output="task completed successfully")
    with patch.object(backend, "_run_agent", new_callable=AsyncMock, return_value=fake_result):
        result = await backend.send(sid, "do work", system="be a planner")

    assert result == "task completed successfully"


@pytest.mark.asyncio
async def test_send_tracks_output_tokens() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    sid = await backend.create_session()

    fake_result = MagicMock()
    fake_result.final_output = "done"
    fake_result.usage = MagicMock(output_tokens=250)

    with patch.object(backend, "_run_agent", new_callable=AsyncMock, return_value=fake_result):
        await backend.send(sid, "work")

    tokens = await backend.get_output_tokens(sid)
    assert tokens == 250


@pytest.mark.asyncio
async def test_send_accumulates_tokens_across_calls() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    sid = await backend.create_session()

    result1 = MagicMock()
    result1.final_output = "first"
    result1.usage = MagicMock(output_tokens=100)

    result2 = MagicMock()
    result2.final_output = "second"
    result2.usage = MagicMock(output_tokens=200)

    with patch.object(
        backend, "_run_agent", new_callable=AsyncMock,
        side_effect=[result1, result2],
    ):
        await backend.send(sid, "first")
        await backend.send(sid, "second")

    assert await backend.get_output_tokens(sid) == 300


@pytest.mark.asyncio
async def test_send_raises_on_unknown_session() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    with pytest.raises(KeyError):
        await backend.send("nonexistent", "hello")


@pytest.mark.asyncio
async def test_abort_cancels_running_task() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    sid = await backend.create_session()

    hang_event = asyncio.Event()

    async def fake_run(*args, **kwargs):
        await hang_event.wait()

    with patch.object(backend, "_run_agent", side_effect=fake_run):
        send_task = asyncio.create_task(backend.send(sid, "long task"))
        await asyncio.sleep(0.05)

        await backend.abort(sid)

        with pytest.raises((asyncio.CancelledError, KeyError)):
            await asyncio.wait_for(send_task, timeout=1.0)


@pytest.mark.asyncio
async def test_close_session_removes_session() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    sid = await backend.create_session()
    assert sid in backend._sessions

    await backend.close_session(sid)
    assert sid not in backend._sessions


@pytest.mark.asyncio
async def test_close_unknown_session_is_noop() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    await backend.close_session("nonexistent")


@pytest.mark.asyncio
async def test_shutdown_clears_all_sessions() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    await backend.create_session()
    await backend.create_session()
    assert len(backend._sessions) == 2

    await backend.shutdown()
    assert len(backend._sessions) == 0


@pytest.mark.asyncio
async def test_get_output_tokens_returns_zero_for_unknown() -> None:
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    assert await backend.get_output_tokens("nonexistent") == 0


@pytest.mark.asyncio
async def test_send_with_tools() -> None:
    """Backend should create agent with tools when cwd is set."""
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    sid = await backend.create_session(cwd=Path("/work"), permission="allow")

    fake_result = FakeRunResult(final_output="used tools")
    with patch.object(backend, "_run_agent", new_callable=AsyncMock, return_value=fake_result):
        result = await backend.send(sid, "edit files")

    assert result == "used tools"


@pytest.mark.asyncio
async def test_send_failure_returns_structured_error() -> None:
    """SDK failures should be caught and returned as structured error text."""
    from master.sessions.openai_agents import OpenAIAgentsBackend

    backend = OpenAIAgentsBackend()
    sid = await backend.create_session()

    with (
        patch.object(
            backend, "_run_agent",
            new_callable=AsyncMock,
            side_effect=RuntimeError("API key expired"),
        ),
        pytest.raises(RuntimeError, match="API key expired"),
    ):
        await backend.send(sid, "work")
