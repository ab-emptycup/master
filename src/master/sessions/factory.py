"""Backend factory and routing.

Creates the right AgentBackend from config and routes sessions
to the correct backend when roles use different backends.
"""
from __future__ import annotations

from pathlib import Path

from master.config import BackendConfig
from master.sessions.backend import AgentBackend


def create_backend(
    name: str,
    *,
    opencode_command: str = "opencode",
) -> AgentBackend:
    """Create a single backend by name."""
    if name == "acp":
        from master.sessions.acp import ACPBackend
        from master.sessions.client import OpenCodeClient
        return ACPBackend(OpenCodeClient(opencode_command))

    if name == "claude":
        from master.sessions.claude_agent import ClaudeAgentBackend
        return ClaudeAgentBackend()

    if name == "openai-agents":
        from master.sessions.openai_agents import OpenAIAgentsBackend
        return OpenAIAgentsBackend()

    if name == "anthropic-api":
        from master.sessions.anthropic_api import AnthropicAPIBackend
        return AnthropicAPIBackend()

    raise ValueError(f"unknown backend: {name!r}")


def create_routing_backend(
    config: BackendConfig,
    *,
    opencode_command: str = "opencode",
) -> AgentBackend:
    """Create backend(s) from config. Returns a single backend when all
    roles share one, or a RoutingBackend for mixed deployments."""
    role_map = {
        "master": config.for_role("master"),
        "planner": config.planner,
        "worker": config.worker,
        "researcher": config.researcher,
    }
    unique = set(role_map.values())

    if len(unique) == 1:
        return create_backend(unique.pop(), opencode_command=opencode_command)

    backends = {
        name: create_backend(name, opencode_command=opencode_command)
        for name in unique
    }
    return RoutingBackend(backends=backends, role_map=role_map)


class RoutingBackend(AgentBackend):
    """Routes create_session to the right backend based on role,
    then tracks which backend owns each session for send/abort/etc."""

    def __init__(
        self,
        backends: dict[str, AgentBackend],
        role_map: dict[str, str],
    ) -> None:
        self._backends = backends
        self._role_map = role_map
        self._session_owner: dict[str, AgentBackend] = {}

    def _resolve(self, role: str | None) -> AgentBackend:
        name = self._role_map.get(role or "", "acp")
        return self._backends[name]

    async def create_session(
        self,
        *,
        cwd: Path | None = None,
        permission: str | None = None,
        model: str | None = None,
        role: str | None = None,
    ) -> str:
        backend = self._resolve(role)
        session_id = await backend.create_session(
            cwd=cwd, permission=permission, model=model,
        )
        self._session_owner[session_id] = backend
        return session_id

    async def send(
        self,
        session_id: str,
        prompt: str,
        *,
        system: str | None = None,
    ) -> str:
        return await self._session_owner[session_id].send(
            session_id, prompt, system=system,
        )

    async def abort(self, session_id: str) -> None:
        backend = self._session_owner.get(session_id)
        if backend:
            await backend.abort(session_id)

    async def close_session(self, session_id: str) -> None:
        backend = self._session_owner.pop(session_id, None)
        if backend:
            await backend.close_session(session_id)

    async def get_output_tokens(self, session_id: str) -> int:
        backend = self._session_owner.get(session_id)
        if backend:
            return await backend.get_output_tokens(session_id)
        return 0

    async def shutdown(self) -> None:
        for backend in self._backends.values():
            await backend.shutdown()
        self._session_owner.clear()
