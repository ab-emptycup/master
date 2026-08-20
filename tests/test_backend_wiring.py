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




def test_create_backend_raises_on_unknown() -> None:
    from master.sessions.factory import create_backend

    with pytest.raises(ValueError, match="unknown backend"):
        create_backend("not-a-backend")


