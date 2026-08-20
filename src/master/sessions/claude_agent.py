"""Claude Agent SDK backend adapter.

Implements AgentBackend using the Claude Agent SDK (claude-agent-sdk).
Each session maps to a set of config that gets passed to query() on send().
The SDK's built-in tools (Read, Write, Edit, Bash, Grep, Glob) replace
custom tool implementations — the agent runs autonomously until done.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from master.sessions.backend import AgentBackend

logger = logging.getLogger(__name__)

WORKER_TOOLS = ["Read", "Write", "Edit", "Bash", "Grep", "Glob"]


def _strip_code_fences(text: str) -> str:
    """Strip markdown code fences (```json...```) from LLM output."""
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.split("\n")
        # Remove opening fence (```json, ```, etc.)
        lines = lines[1:]
        # Remove closing fence
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines)
    return text


@dataclass
class _ClaudeSession:
    model: str | None = None
    cwd: Path | None = None
    permission: str | None = None
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    active_task: asyncio.Task | None = None


@dataclass
class _QueryOptions:
    """Backend-internal options passed to _run_query for testability."""

    model: str
    system_prompt: str | None
    cwd: str | None
    permission_mode: str
    allowed_tools: list[str] = field(default_factory=list)


class ClaudeAgentBackend(AgentBackend):
    """AgentBackend backed by the Claude Agent SDK."""

    def __init__(self) -> None:
        self._sessions: dict[str, _ClaudeSession] = {}

    async def create_session(
        self,
        *,
        cwd: Path | None = None,
        permission: str | None = None,
        model: str | None = None,
        role: str | None = None,
    ) -> str:
        session_id = f"claude-{uuid4().hex[:12]}"
        self._sessions[session_id] = _ClaudeSession(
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
            has_tools = info.permission == "allow"
            options = _QueryOptions(
                model=info.model or "claude-sonnet-5",
                system_prompt=system,
                cwd=str(info.cwd) if info.cwd else None,
                permission_mode="bypassPermissions" if has_tools else "plan",
                allowed_tools=WORKER_TOOLS if has_tools else [],
            )

            text_parts: list[str] = []
            async for message in self._run_query(
                prompt=prompt, options=options,
            ):
                if hasattr(message, "content"):
                    for block in message.content:
                        block_type = type(block).__name__
                        if block_type == "TextBlock" or (
                            getattr(block, "type", None) == "text"
                        ):
                            text_parts.append(block.text)
                if hasattr(message, "total_cost_usd") and message.total_cost_usd:
                    info.cost_usd += message.total_cost_usd
                if hasattr(message, "usage") and message.usage:
                    usage = message.usage
                    if isinstance(usage, dict):
                        info.input_tokens += usage.get("input_tokens", 0)
                        info.input_tokens += usage.get("cache_read_input_tokens", 0)
                        info.input_tokens += usage.get("cache_creation_input_tokens", 0)
                        info.output_tokens += usage.get("output_tokens", 0)

            result = "\n".join(text_parts) if text_parts else ""
            return _strip_code_fences(result)
        finally:
            info.active_task = None

    async def _run_query(
        self,
        *,
        prompt: str,
        options: _QueryOptions,
    ):
        """Build SDK options and run query. Separated for testability."""
        try:
            from claude_agent_sdk import ClaudeAgentOptions, query
        except ImportError as exc:
            raise RuntimeError(
                "claude-agent-sdk not installed. "
                "Install with: pip install claude-agent-sdk"
            ) from exc

        sdk_options = ClaudeAgentOptions(
            model=options.model,
            system_prompt=options.system_prompt,
            cwd=options.cwd,
            permission_mode=options.permission_mode,
            allowed_tools=options.allowed_tools,
        )
        async for message in query(prompt=prompt, options=sdk_options):
            yield message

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

    async def get_input_tokens(self, session_id: str) -> int:
        info = self._sessions.get(session_id)
        return info.input_tokens if info else 0

    async def shutdown(self) -> None:
        for info in self._sessions.values():
            if info.active_task:
                info.active_task.cancel()
        self._sessions.clear()
