"""Raw Anthropic API backend.

Uses client.messages.create() directly — no agent loop, no tools,
no subprocess. Ideal for roles that just need text-in/text-out
(router, summarizer) where the Agent SDK's overhead is unnecessary.

Auth: picks up ANTHROPIC_API_KEY or ant auth login profile automatically.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from master.sessions.backend import AgentBackend

logger = logging.getLogger(__name__)

DEFAULT_MAX_TOKENS = 4096


@dataclass
class _APISession:
    model: str | None = None
    cwd: Path | None = None
    permission: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    active_task: asyncio.Task | None = None


class AnthropicAPIBackend(AgentBackend):
    """AgentBackend using the Anthropic Messages API directly."""

    def __init__(self, client=None) -> None:
        self._client = client
        self._sessions: dict[str, _APISession] = {}

    def _get_client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.AsyncAnthropic()
        return self._client

    async def create_session(
        self,
        *,
        cwd: Path | None = None,
        permission: str | None = None,
        model: str | None = None,
        role: str | None = None,
    ) -> str:
        session_id = f"ant-{uuid4().hex[:12]}"
        self._sessions[session_id] = _APISession(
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
        info.active_task = asyncio.current_task()

        try:
            client = self._get_client()
            kwargs: dict = {
                "model": info.model or "claude-sonnet-5",
                "max_tokens": DEFAULT_MAX_TOKENS,
                "messages": [{"role": "user", "content": prompt}],
            }
            if system:
                kwargs["system"] = system

            response = await client.messages.create(**kwargs)

            if hasattr(response, "usage") and response.usage:
                info.input_tokens += getattr(response.usage, "input_tokens", 0)
                info.output_tokens += getattr(response.usage, "output_tokens", 0)

            text_parts = []
            for block in response.content:
                if getattr(block, "type", None) == "text":
                    text_parts.append(block.text)

            return "\n".join(text_parts)
        finally:
            info.active_task = None

    async def abort(self, session_id: str) -> None:
        info = self._sessions.get(session_id)
        if info and info.active_task:
            info.active_task.cancel()

    async def close_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    async def get_output_tokens(self, session_id: str) -> int:
        info = self._sessions.get(session_id)
        return info.output_tokens if info else 0

    async def get_input_tokens(self, session_id: str) -> int:
        info = self._sessions.get(session_id)
        return info.input_tokens if info else 0

    async def shutdown(self) -> None:
        self._sessions.clear()
