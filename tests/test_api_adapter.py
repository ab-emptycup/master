"""Tests for APIAdapter — stateless Anthropic API."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.adapters.base import ExploreResult, ModelAdapter, PlanResult


def test_api_adapter_is_model_adapter():
    from master.adapters.api import APIAdapter

    adapter = APIAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    assert isinstance(adapter, ModelAdapter)


@pytest.mark.asyncio
async def test_explore_calls_api():
    from master.adapters.api import APIAdapter

    adapter = APIAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")

    mock_response = MagicMock()
    mock_response.content = [MagicMock(type="text", text="found things")]
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=mock_response)
    adapter._client = mock_client

    result = await adapter.explore("how does auth work", "research", cwd=Path("/tmp"))
    assert isinstance(result, ExploreResult)
    assert "found things" in result.summary


@pytest.mark.asyncio
async def test_plan_calls_api():
    from master.adapters.api import APIAdapter

    adapter = APIAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")

    mock_response = MagicMock()
    mock_response.content = [MagicMock(type="text", text="step 1, step 2")]
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=mock_response)
    adapter._client = mock_client

    result = await adapter.plan("add feature", "feature", cwd=Path("/tmp"))
    assert isinstance(result, PlanResult)


@pytest.mark.asyncio
async def test_implement_raises():
    from master.adapters.api import APIAdapter

    adapter = APIAdapter(inbox=None, task_id="t1")
    with pytest.raises(NotImplementedError, match="no tools"):
        await adapter.implement(PlanResult(summary="plan"), cwd=Path("/tmp"))


@pytest.mark.asyncio
async def test_review_returns_approved():
    from master.adapters.api import APIAdapter
    from master.adapters.base import ImplementResult, ReviewResult

    adapter = APIAdapter(inbox=None, task_id="t1")
    result = await adapter.review(
        ImplementResult(success=True, summary="done"),
        cwd=Path("/tmp"),
    )
    assert isinstance(result, ReviewResult)
    assert result.approved
