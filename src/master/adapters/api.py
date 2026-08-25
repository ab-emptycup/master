"""APIAdapter — stateless Anthropic API for tool-less roles.

Single messages.create() per phase. Used for roles that don't need tools
(router, summarizer). execute() raises — API can't edit files.
"""
from __future__ import annotations

import logging

from master.adapters.base import (
    DesignResult,
    ExploreResult,
    ModelAdapter,
    PlanResult,
    ReviewResult,
)
from master.inbox.manager import InboxManager

logger = logging.getLogger(__name__)


class APIAdapter(ModelAdapter):
    """ModelAdapter using the Anthropic Messages API directly."""

    def __init__(
        self,
        model: str = "claude-sonnet-5",
        *,
        inbox: InboxManager | None,
        task_id: str,
    ) -> None:
        super().__init__(inbox=inbox, task_id=task_id)
        self._model = model
        self._client = None

    async def _call(self, prompt: str, system: str | None = None) -> str:
        if self._client is None:
            import anthropic
            self._client = anthropic.AsyncAnthropic()
        response = await self._client.messages.create(
            model=self._model,
            max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
            **({"system": system} if system else {}),
        )
        return "\n".join(
            b.text for b in response.content
            if getattr(b, "type", None) == "text"
        )

    async def explore(self, task_summary, *, cwd):
        response = await self._call(
            f"Explore this: {task_summary}\n\n"
            f"Report only what you find. Do NOT propose solutions or plans.\n"
            f"Present findings as a brief with as few markdown ## sections as possible.\n"
            f"Section headings: 1-2 words only. No section may exceed 30 lines.\n"
            f"Keep bullets short — one fact per bullet. No preamble before first heading.\n"
            f"Include relevant file paths and branch names.\n"
            f"End with 'Open questions' if anything is unclear.",
            system="You are a code researcher. Report findings only, no recommendations.",
        )
        return ExploreResult(summary=response, raw=response)

    async def design(self, task_summary, *, cwd):
        response = await self._call(
            f"Design an approach for: {task_summary}",
            system="You are a software designer. Be concise.",
        )
        return DesignResult(summary=response, raw=response)

    async def plan(self, task_summary, *, cwd):
        response = await self._call(
            f"Plan the implementation for: {task_summary}",
            system="You are a planner. Return a concrete plan.",
        )
        return PlanResult(summary=response, raw=response)

    async def implement(self, plan_result, *, cwd):
        raise NotImplementedError(
            "APIAdapter has no tools — cannot execute code changes"
        )

    async def review(self, result, *, cwd):
        return ReviewResult(approved=True)

    async def rework(self, issues: list[str], *, cwd):
        raise NotImplementedError("APIAdapter cannot execute code changes")
