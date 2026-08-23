"""Shared helpers for integration tests."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from master.adapters.base import (
    DesignResult,
    ExploreResult,
    ImplementResult,
    PlanResult,
    ReviewResult,
)
from master.roles.agent import Agent, ProjectConfig


def mock_adapter(*, files=("calc.py",), approved=True):
    """Create a mock ModelAdapter with realistic defaults."""
    adapter = MagicMock()
    adapter.explore = AsyncMock(return_value=ExploreResult(summary="explored codebase"))
    adapter.design = AsyncMock(return_value=DesignResult(summary="designed solution"))
    adapter.plan = AsyncMock(return_value=PlanResult(
        summary="implementation plan",
        briefs=[{"summary": "add divide function", "files": list(files)}],
    ))
    adapter.implement = AsyncMock(return_value=ImplementResult(
        success=True, summary="implemented changes", files_changed=list(files),
    ))
    adapter.review = AsyncMock(return_value=ReviewResult(approved=approved))
    adapter.rework = AsyncMock(return_value=ImplementResult(
        success=True, summary="reworked", files_changed=list(files),
    ))
    adapter.shutdown = AsyncMock()
    adapter.send_feedback = MagicMock()
    adapter._pending_feedback = []
    return adapter


def mock_worktrees(tmp_path: Path):
    """Create a mock WorktreeManager."""
    wt_path = tmp_path / "worktree"
    wt_path.mkdir(exist_ok=True)
    wt = MagicMock()
    wt.create = AsyncMock(return_value=wt_path)
    wt.rebase = AsyncMock(return_value=MagicMock(success=True))
    wt.fast_forward = AsyncMock(return_value=["calc.py"])
    wt.cleanup = AsyncMock()
    return wt


def make_agent(harness, *, worktrees=None, mock_integrate=True):
    """Create an Agent with mocked worktrees and optionally mocked _integrate."""
    wt = worktrees or mock_worktrees(harness.tmp_path)
    agent = Agent(
        harness.store, harness.bus, wt, harness.inbox,
        ProjectConfig(name="calculator", path=harness.project_path),
        backend="claude", pool=MagicMock(), workers=MagicMock(),
    )
    if mock_integrate:
        agent._integrate = AsyncMock()
    return agent
