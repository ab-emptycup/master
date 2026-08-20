"""Tests for adapter factory."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest


def test_creates_agent_adapter_for_claude():
    from master.adapters.agent import AgentAdapter
    from master.adapters.factory import create_adapter

    adapter = create_adapter("claude", model="claude-sonnet-5", task_id="t1")
    assert isinstance(adapter, AgentAdapter)


def test_creates_session_adapter_for_acp():
    from master.adapters.factory import create_adapter
    from master.adapters.session import SessionAdapter

    adapter = create_adapter(
        "acp", pool=AsyncMock(), workers=AsyncMock(), task_id="t1",
    )
    assert isinstance(adapter, SessionAdapter)


def test_creates_api_adapter_for_anthropic_api():
    from master.adapters.api import APIAdapter
    from master.adapters.factory import create_adapter

    adapter = create_adapter("anthropic-api", model="claude-sonnet-5", task_id="t1")
    assert isinstance(adapter, APIAdapter)


def test_raises_on_unknown():
    from master.adapters.factory import create_adapter

    with pytest.raises(ValueError, match="unknown backend"):
        create_adapter("not-a-backend", task_id="t1")


def test_acp_requires_pool():
    from master.adapters.factory import create_adapter

    with pytest.raises(ValueError, match="requires pool"):
        create_adapter("acp", task_id="t1")
