"""OpenAI Agents SDK backend adapter.

Implements AgentBackend using the OpenAI Agents SDK. Each session maps
to one SDK Agent instance. The SDK runner handles tool loops internally
and returns only the final result.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from master.sessions.backend import AgentBackend

logger = logging.getLogger(__name__)


@dataclass
class _SDKSession:
    model: str | None = None
    cwd: Path | None = None
    permission: str | None = None
    output_tokens: int = 0
    active_task: asyncio.Task | None = None


class OpenAIAgentsBackend(AgentBackend):
    """AgentBackend backed by the OpenAI Agents SDK."""

    def __init__(self) -> None:
        self._sessions: dict[str, _SDKSession] = {}

    async def create_session(
        self,
        *,
        cwd: Path | None = None,
        permission: str | None = None,
        model: str | None = None,
        role: str | None = None,
    ) -> str:
        session_id = f"oai-{uuid4().hex[:12]}"
        self._sessions[session_id] = _SDKSession(
            model=model, cwd=cwd, permission=permission,
        )
        return session_id

    async def send(
        self,
        session_id: str,
        prompt: str,
        *,
        system: str | None = None,
    ) -> str:
        info = self._sessions[session_id]

        task = asyncio.current_task()
        info.active_task = task

        try:
            result = await self._run_agent(
                prompt=prompt,
                system=system,
                model=info.model,
                cwd=info.cwd,
                permission=info.permission,
            )
        finally:
            info.active_task = None

        if hasattr(result, "usage") and result.usage:
            info.output_tokens += getattr(result.usage, "output_tokens", 0)

        return result.final_output

    async def _run_agent(
        self,
        *,
        prompt: str,
        system: str | None,
        model: str | None,
        cwd: Path | None,
        permission: str | None,
    ):
        """Run an SDK agent. Separated for testability."""
        try:
            from agents import Agent, Runner
        except ImportError as exc:
            raise RuntimeError(
                "openai-agents SDK not installed. "
                "Install with: pip install openai-agents"
            ) from exc

        tools = []
        if cwd and permission == "allow":
            from master.sessions.tools import make_tools
            tools = make_tools(cwd)

        agent = Agent(
            name="master-worker",
            instructions=system or "You are a helpful assistant.",
            model=model or "gpt-4o",
            tools=tools,
        )

        return await Runner.run(agent, prompt)

    async def abort(self, session_id: str) -> None:
        info = self._sessions.get(session_id)
        if info and info.active_task:
            info.active_task.cancel()

    async def close_session(self, session_id: str) -> None:
        info = self._sessions.pop(session_id, None)
        if info and info.active_task:
            info.active_task.cancel()

    async def get_output_tokens(self, session_id: str) -> int:
        info = self._sessions.get(session_id)
        return info.output_tokens if info else 0

    async def shutdown(self) -> None:
        for info in self._sessions.values():
            if info.active_task:
                info.active_task.cancel()
        self._sessions.clear()
