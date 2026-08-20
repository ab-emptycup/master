from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class AgentBackend(ABC):
    """Backend-neutral interface for agent session management.

    Each backend (ACP, OpenAI Agents SDK, etc.) implements this contract.
    The SessionPool uses it to create sessions, send prompts, and manage
    lifecycle without knowing the underlying execution model.
    """

    @abstractmethod
    async def create_session(
        self,
        *,
        cwd: Path | None = None,
        permission: str | None = None,
        model: str | None = None,
        role: str | None = None,
    ) -> str:
        """Create a new session. Returns a session ID string."""

    @abstractmethod
    async def send(
        self,
        session_id: str,
        prompt: str,
        *,
        system: str | None = None,
    ) -> str:
        """Send a prompt to the session and return the response text."""

    @abstractmethod
    async def abort(self, session_id: str) -> None:
        """Cancel the active request in a session."""

    @abstractmethod
    async def close_session(self, session_id: str) -> None:
        """Release resources for a single session."""

    @abstractmethod
    async def get_output_tokens(self, session_id: str) -> int:
        """Return cumulative output tokens for a session."""

    async def get_input_tokens(self, session_id: str) -> int:
        """Return cumulative input tokens for a session. Optional — defaults to 0."""
        return 0

    @abstractmethod
    async def shutdown(self) -> None:
        """Release all backend resources."""
