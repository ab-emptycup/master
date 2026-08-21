"""Tests for ModelAdapter.rework() across all adapters."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.adapters.base import ImplementResult


@pytest.mark.asyncio
async def test_api_adapter_rework_raises():
    from master.adapters.api import APIAdapter
    adapter = APIAdapter(model="claude-haiku-4-5", inbox=None, task_id="t1")
    with pytest.raises(NotImplementedError):
        await adapter.rework(["fix bug"], cwd=Path("/tmp"))


@pytest.mark.asyncio
async def test_session_adapter_rework_delegates_to_implement():
    from master.adapters.session import SessionAdapter
    pool = MagicMock()
    workers = MagicMock()
    adapter = SessionAdapter(pool=pool, workers=workers, inbox=None, task_id="t1", model=None)
    # Mock implement to return a result
    adapter.implement = AsyncMock(return_value=ImplementResult(
        success=True, summary="fixed", files_changed=["a.py"],
    ))
    result = await adapter.rework(["fix edge case"], cwd=Path("/tmp"))
    assert result.success
    # Verify implement was called with a PlanResult containing the issues as briefs
    call_args = adapter.implement.call_args
    plan = call_args[0][0]
    assert len(plan.briefs) == 1
    assert "fix edge case" in plan.briefs[0]["summary"]


@pytest.mark.asyncio
async def test_agent_adapter_rework_queries_sdk():
    from master.adapters.agent import AgentAdapter
    adapter = AgentAdapter(model="claude-haiku-4-5", inbox=None, task_id="t1")
    adapter._query = AsyncMock(return_value="Fixed the issues")
    adapter._git_diff_files = MagicMock(return_value=["a.py"])
    with patch.object(adapter, "_ensure_client", new_callable=AsyncMock):
        result = await adapter.rework(["missing error handling"], cwd=Path("/tmp"))
    assert result.success
    assert "a.py" in result.files_changed
    prompt = adapter._query.call_args[0][0]
    assert "missing error handling" in prompt
