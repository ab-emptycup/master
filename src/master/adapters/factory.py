"""Adapter factory — create ModelAdapter from config."""
from __future__ import annotations

from master.adapters.base import ModelAdapter
from master.inbox.manager import InboxManager


def create_adapter(
    backend: str,
    *,
    model: str | None = None,
    inbox: InboxManager | None = None,
    task_id: str = "",
    pool=None,
    workers=None,
) -> ModelAdapter:
    """Create a ModelAdapter by backend name."""
    if backend == "claude":
        from master.adapters.agent import AgentAdapter
        return AgentAdapter(
            model=model or "claude-sonnet-5", inbox=inbox, task_id=task_id,
        )

    if backend == "acp":
        from master.adapters.session import SessionAdapter
        if pool is None:
            raise ValueError("acp backend requires pool")
        return SessionAdapter(
            pool=pool, workers=workers, inbox=inbox,
            task_id=task_id, model=model,
        )

    if backend in ("anthropic-api", "openai-agents"):
        from master.adapters.api import APIAdapter
        return APIAdapter(
            model=model or "claude-sonnet-5", inbox=inbox, task_id=task_id,
        )

    raise ValueError(f"unknown backend: {backend!r}")
