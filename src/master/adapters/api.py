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
        self._input_tokens = 0
        self._output_tokens = 0

    def tokens(self) -> tuple[int, int]:
        return (self._input_tokens, self._output_tokens)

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
        usage = getattr(response, "usage", None)
        if usage is not None:
            self._input_tokens += getattr(usage, "input_tokens", 0) or 0
            self._output_tokens += getattr(usage, "output_tokens", 0) or 0
        return "\n".join(
            b.text for b in response.content
            if getattr(b, "type", None) == "text"
        )

    async def explore(self, task_summary, *, cwd):
        response = await self._call(
            f"Explore this: {task_summary}\n\n"
            f"Focus on user experience — what does the user see and do?\n"
            f"Only mention code/files if explicitly asked.\n"
            f"Report only what you find. No solutions or plans.\n"
            f"Use as few ## sections as possible, 1-2 word headings.\n"
            f"Bullets under 80 chars. No preamble before first heading.\n"
            f"End with 'Open questions' if anything is unclear.",
            system="You are a UX researcher. Report findings only, no recommendations.",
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
