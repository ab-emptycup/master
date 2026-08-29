"""Tests for the AgentAdapter — Claude SDK with ClaudeSDKClient."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from master.adapters.base import (
    DesignResult,
    ImplementResult,
    ExploreResult,
    ModelAdapter,
    PlanResult,
)


def test_agent_adapter_is_model_adapter():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    assert isinstance(adapter, ModelAdapter)


@pytest.mark.asyncio
async def test_explore_returns_explore_result():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with (
        patch.object(adapter, "_query", new_callable=AsyncMock, return_value="found relevant code"),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.explore("fix bug", cwd=Path("/tmp"))

    assert isinstance(result, ExploreResult)
    assert "found relevant code" in result.summary


@pytest.mark.asyncio
async def test_design_returns_design_result():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with (
        patch.object(adapter, "_query", new_callable=AsyncMock, return_value="proposed approach"),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.design("add auth", cwd=Path("/tmp"))

    assert isinstance(result, DesignResult)
    assert "proposed approach" in result.summary


@pytest.mark.asyncio
async def test_plan_returns_plan_result():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with (
        patch.object(adapter, "_query", new_callable=AsyncMock, return_value="step 1, step 2"),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.plan("add feature", cwd=Path("/tmp"))

    assert isinstance(result, PlanResult)
    assert not result.already_done


@pytest.mark.asyncio
async def test_plan_detects_already_done():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with patch.object(
        adapter, "_query", new_callable=AsyncMock,
        return_value="This is already implemented in auth.py",
    ), patch.object(adapter, "_ensure_client", new_callable=AsyncMock):
        result = await adapter.plan("add auth", cwd=Path("/tmp"))

    assert result.already_done


@pytest.mark.asyncio
async def test_implement_uses_git_diff_for_files():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")

    with (
        patch.object(adapter, "_query", new_callable=AsyncMock, return_value="edited files"),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
        patch.object(
            adapter, "_git_diff_files",
            new_callable=AsyncMock, return_value=["src/auth.py", "tests/test_auth.py"],
        ),
    ):
        result = await adapter.implement(PlanResult(summary="add auth"), cwd=Path("/tmp"))

    assert isinstance(result, ImplementResult)
    assert result.success
    assert result.files_changed == ["src/auth.py", "tests/test_auth.py"]


@pytest.mark.asyncio
async def test_implement_fails_when_no_files_changed():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")

    with (
        patch.object(
            adapter, "_query", new_callable=AsyncMock,
            return_value="explored but didn't edit",
        ),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
        patch.object(adapter, "_git_diff_files", new_callable=AsyncMock, return_value=[]),
    ):
        result = await adapter.implement(PlanResult(summary="fix"), cwd=Path("/tmp"))

    assert not result.success
    assert "no files" in result.error


@pytest.mark.asyncio
async def test_review_detects_issues():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with (
        patch.object(
            adapter, "_query", new_callable=AsyncMock,
            return_value="Found 2 test failures in test_auth.py\nVERDICT: FAIL",
        ),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.review(
            ImplementResult(success=True, summary="done", files_changed=["auth.py"]),
            cwd=Path("/tmp"),
        )

    assert not result.approved


@pytest.mark.asyncio
async def test_review_approves_clean():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    with (
        patch.object(
            adapter, "_query", new_callable=AsyncMock,
            return_value="All tests pass. Lint clean. Changes look good.\nVERDICT: PASS",
        ),
        patch.object(adapter, "_ensure_client", new_callable=AsyncMock),
    ):
        result = await adapter.review(
            ImplementResult(success=True, summary="done", files_changed=["auth.py"]),
            cwd=Path("/tmp"),
        )

    assert result.approved


@pytest.mark.asyncio
async def test_shutdown():
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    # No client created yet — shutdown should be safe
    await adapter.shutdown()


# --- token accounting ---


class TextBlock:
    def __init__(self, text: str) -> None:
        self.text = text


class AssistantMessage:
    def __init__(self, content: list, usage=None) -> None:
        self.content = content
        self.usage = usage


class ResultMessage:
    def __init__(self, usage) -> None:
        self.usage = usage


class _FakeClient:
    """Stands in for ClaudeSDKClient — replays scripted message batches."""

    def __init__(self, batches: list[list]) -> None:
        self._batches = list(batches)
        self.prompts: list[str] = []

    async def query(self, prompt: str) -> None:
        self.prompts.append(prompt)

    def receive_response(self):
        batch = self._batches.pop(0)

        async def _gen():
            for message in batch:
                yield message

        return _gen()


def _adapter_with(batches: list[list]):
    from master.adapters.agent import AgentAdapter

    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    adapter._client = _FakeClient(batches)
    return adapter


@pytest.mark.asyncio
async def test_query_accumulates_usage():
    adapter = _adapter_with([[
        AssistantMessage([TextBlock("hello")]),
        ResultMessage({"input_tokens": 100, "output_tokens": 20}),
    ]])

    text = await adapter._query("go")

    assert text == "hello"
    assert adapter.tokens() == (100, 20)


@pytest.mark.asyncio
async def test_cache_reads_excluded_from_input():
    adapter = _adapter_with([[
        ResultMessage({
            "input_tokens": 1_000,
            "cache_read_input_tokens": 50_000,
            "output_tokens": 10,
        }),
    ]])

    await adapter._query("go")

    assert adapter.tokens() == (1_000, 10)
    assert adapter._cache_read_tokens == 50_000


@pytest.mark.asyncio
async def test_usage_accumulates_across_phases():
    adapter = _adapter_with([
        [ResultMessage({"input_tokens": 100, "output_tokens": 20})],
        [ResultMessage({"input_tokens": 5, "output_tokens": 3})],
    ])

    await adapter._query("first")
    await adapter._query("second")

    assert adapter.tokens() == (105, 23)


@pytest.mark.asyncio
async def test_usage_as_object_not_dict():
    """SDK may hand back a dataclass — attribute access must still count."""

    class _Usage:
        input_tokens = 300
        output_tokens = 40
        cache_read_input_tokens = 9_000

    adapter = _adapter_with([[ResultMessage(_Usage())]])

    await adapter._query("go")

    assert adapter.tokens() == (300, 40)


@pytest.mark.asyncio
async def test_tokens_update_from_assistant_message_usage():
    """Per-turn usage on AssistantMessage gives live token updates during tool loops."""
    adapter = _adapter_with([[
        AssistantMessage([TextBlock("turn 1")], usage={"input_tokens": 500, "output_tokens": 80}),
        AssistantMessage([TextBlock("turn 2")], usage={"input_tokens": 600, "output_tokens": 90}),
        ResultMessage({"input_tokens": 1_100, "output_tokens": 170}),
    ]])

    # After the first AssistantMessage, tokens must already reflect turn 1
    # (so on_activity callbacks see live values).
    collected = []

    original_query = adapter._client.receive_response

    async def _intercept():
        gen = original_query()
        async for msg in gen:
            yield msg
            if type(msg).__name__ == "AssistantMessage":
                collected.append(adapter.tokens())

    adapter._client.receive_response = _intercept

    await adapter._query("go")

    # tokens() after each AssistantMessage should reflect cumulative per-turn usage
    assert collected[0] == (500, 80), "turn 1 tokens not visible after first AssistantMessage"
    assert collected[1] == (1_100, 170), "turn 2 tokens not visible after second AssistantMessage"
    # final total must match (no double-counting from ResultMessage)
    assert adapter.tokens() == (1_100, 170)


@pytest.mark.asyncio
async def test_result_message_fallback_when_no_assistant_usage():
    """When AssistantMessage has no usage, ResultMessage is still the source of truth."""
    adapter = _adapter_with([[
        AssistantMessage([TextBlock("hello")]),
        ResultMessage({"input_tokens": 100, "output_tokens": 20}),
    ]])

    await adapter._query("go")

    assert adapter.tokens() == (100, 20)


def test_session_adapter_reports_zero_tokens():
    """ACP path is persisted by SessionPool — the adapter must not double-count."""
    from master.adapters.session import SessionAdapter

    adapter = SessionAdapter(pool=None, workers=None, inbox=None, task_id="t1")

    assert adapter.tokens() == (0, 0)


def test_base_adapter_defaults_to_zero_tokens():
    assert ModelAdapter.tokens(object()) == (0, 0)
