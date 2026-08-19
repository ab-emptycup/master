"""Tests for the Claude Agent SDK backend adapter.

All tests mock the SDK — no network or API calls.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import pytest

from master.sessions.backend import AgentBackend

# ---- Fake SDK message types ----

class TextBlock:
    """Mimics real SDK TextBlock — NO .type attribute, just .text."""
    def __init__(self, text: str = "agent response"):
        self.text = text


@dataclass
class FakeToolUseBlock:
    type: str = "tool_use"
    name: str = "Read"
    input: dict = None


@dataclass
class FakeAssistantMessage:
    content: list = None

    def __post_init__(self):
        if self.content is None:
            self.content = [TextBlock()]


@dataclass
class FakeResultMessage:
    result: str = "success"
    terminal_reason: str = "end_turn"
    total_cost_usd: float = 0.001


# ---- Tests ----

def test_claude_backend_is_agent_backend() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend
    backend = ClaudeAgentBackend()
    assert isinstance(backend, AgentBackend)


@pytest.mark.asyncio
async def test_create_session_returns_unique_ids() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend
    backend = ClaudeAgentBackend()
    s1 = await backend.create_session()
    s2 = await backend.create_session()
    assert s1 != s2
    assert s1.startswith("claude-")


@pytest.mark.asyncio
async def test_create_session_stores_config() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend
    backend = ClaudeAgentBackend()
    sid = await backend.create_session(
        model="claude-opus-5", cwd=Path("/work"), permission="allow",
    )
    info = backend._sessions[sid]
    assert info.model == "claude-opus-5"
    assert info.cwd == Path("/work")
    assert info.permission == "allow"


@pytest.mark.asyncio
async def test_send_calls_query_and_returns_text() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session(model="claude-sonnet-5")

    async def fake_query(**kwargs):
        yield FakeAssistantMessage(content=[TextBlock(text="task done")])
        yield FakeResultMessage(total_cost_usd=0.005)

    with patch.object(backend, "_run_query", side_effect=fake_query):
        result = await backend.send(sid, "do work", system="be a worker")

    assert result == "task done"


@pytest.mark.asyncio
async def test_send_concatenates_multiple_text_blocks() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session()

    async def fake_query(**kwargs):
        yield FakeAssistantMessage(content=[
            TextBlock(text="part one"),
            FakeToolUseBlock(name="Bash"),
            TextBlock(text="part two"),
        ])
        yield FakeResultMessage()

    with patch.object(backend, "_run_query", side_effect=fake_query):
        result = await backend.send(sid, "work")

    assert "part one" in result
    assert "part two" in result


@pytest.mark.asyncio
async def test_send_tracks_cost() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session()

    async def fake_query(**kwargs):
        yield FakeAssistantMessage()
        yield FakeResultMessage(total_cost_usd=0.01)

    with patch.object(backend, "_run_query", side_effect=fake_query):
        await backend.send(sid, "work")

    assert backend._sessions[sid].cost_usd == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_send_accumulates_cost_across_calls() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session()

    async def fake_query(**kwargs):
        yield FakeAssistantMessage(content=[TextBlock(text="done")])
        yield FakeResultMessage(total_cost_usd=0.005)

    with patch.object(backend, "_run_query", side_effect=fake_query):
        await backend.send(sid, "first")

    with patch.object(backend, "_run_query", side_effect=fake_query):
        await backend.send(sid, "second")

    assert backend._sessions[sid].cost_usd == pytest.approx(0.01)


@pytest.mark.asyncio
async def test_send_raises_on_unknown_session() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    with pytest.raises(KeyError):
        await backend.send("nonexistent", "hello")


@pytest.mark.asyncio
async def test_send_with_permission_allow_uses_tools() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session(permission="allow", cwd=Path("/work"))

    captured_kwargs = {}

    async def fake_query(**kwargs):
        captured_kwargs.update(kwargs)
        yield FakeAssistantMessage()
        yield FakeResultMessage()

    with patch.object(backend, "_run_query", side_effect=fake_query):
        await backend.send(sid, "edit files")

    opts = captured_kwargs.get("options")
    assert opts is not None
    assert opts.permission_mode == "bypassPermissions"
    assert len(opts.allowed_tools) > 0


@pytest.mark.asyncio
async def test_send_with_permission_deny_disables_tools() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session(permission="deny")

    captured_kwargs = {}

    async def fake_query(**kwargs):
        captured_kwargs.update(kwargs)
        yield FakeAssistantMessage()
        yield FakeResultMessage()

    with patch.object(backend, "_run_query", side_effect=fake_query):
        await backend.send(sid, "classify this input")

    opts = captured_kwargs.get("options")
    assert opts is not None
    assert opts.allowed_tools == []


@pytest.mark.asyncio
async def test_abort_cancels_running_task() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session()

    hang_event = asyncio.Event()

    async def fake_query(**kwargs):
        await hang_event.wait()
        yield FakeAssistantMessage()

    with patch.object(backend, "_run_query", side_effect=fake_query):
        send_task = asyncio.create_task(backend.send(sid, "long task"))
        await asyncio.sleep(0.05)

        await backend.abort(sid)

        with pytest.raises((asyncio.CancelledError, KeyError)):
            await asyncio.wait_for(send_task, timeout=1.0)


@pytest.mark.asyncio
async def test_close_session_removes_session() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session()
    assert sid in backend._sessions

    await backend.close_session(sid)
    assert sid not in backend._sessions


@pytest.mark.asyncio
async def test_close_unknown_session_is_noop() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    await backend.close_session("nonexistent")


@pytest.mark.asyncio
async def test_shutdown_clears_all_sessions() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    await backend.create_session()
    await backend.create_session()
    assert len(backend._sessions) == 2

    await backend.shutdown()
    assert len(backend._sessions) == 0


@pytest.mark.asyncio
async def test_get_output_tokens_returns_zero_for_unknown() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    assert await backend.get_output_tokens("nonexistent") == 0


@pytest.mark.asyncio
async def test_send_passes_system_prompt() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session()

    captured_kwargs = {}

    async def fake_query(**kwargs):
        captured_kwargs.update(kwargs)
        yield FakeAssistantMessage()
        yield FakeResultMessage()

    with patch.object(backend, "_run_query", side_effect=fake_query):
        await backend.send(sid, "plan", system="You are a planner.")

    opts = captured_kwargs["options"]
    assert opts.system_prompt == "You are a planner."


@pytest.mark.asyncio
async def test_send_passes_cwd() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session(cwd=Path("/my/project"))

    captured_kwargs = {}

    async def fake_query(**kwargs):
        captured_kwargs.update(kwargs)
        yield FakeAssistantMessage()
        yield FakeResultMessage()

    with patch.object(backend, "_run_query", side_effect=fake_query):
        await backend.send(sid, "work")

    opts = captured_kwargs["options"]
    assert str(opts.cwd) == "/my/project"


@pytest.mark.asyncio
async def test_send_failure_propagates() -> None:
    from master.sessions.claude_agent import ClaudeAgentBackend

    backend = ClaudeAgentBackend()
    sid = await backend.create_session()

    async def failing_query(**kwargs):
        raise RuntimeError("SDK not installed")
        yield  # noqa: F841 — makes it an async generator

    with (
        patch.object(backend, "_run_query", side_effect=failing_query),
        pytest.raises(RuntimeError, match="SDK not installed"),
    ):
        await backend.send(sid, "work")


def test_claude_backend_in_valid_backends() -> None:
    from master.config import VALID_BACKENDS
    assert "claude" in VALID_BACKENDS


def test_strip_code_fences_removes_json_fence() -> None:
    from master.sessions.claude_agent import _strip_code_fences

    assert _strip_code_fences('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert _strip_code_fences('```\nplain\n```') == "plain"
    assert _strip_code_fences('{"a": 1}') == '{"a": 1}'
    assert _strip_code_fences("no fences") == "no fences"
    assert _strip_code_fences('  ```json\n{"a": 1}\n```  ') == '{"a": 1}'


def test_config_accepts_claude_backend(tmp_path: Path) -> None:
    from master.config import MasterConfig

    path = tmp_path / "master.toml"
    path.write_text(
        f"""[master]
opencode_command = "true"

[backends]
router = "claude"
planner = "claude"
worker = "claude"

[[projects]]
name = "alpha"
path = "{tmp_path}"
""",
        encoding="utf-8",
    )

    config = MasterConfig.load(path)
    assert config.backends.router == "claude"
    assert config.backends.planner == "claude"
    assert config.backends.worker == "claude"
