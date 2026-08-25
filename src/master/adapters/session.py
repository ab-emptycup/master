"""SessionAdapter — ACP multi-worker flow behind ModelAdapter.

Wraps the existing pool-based prompt → JSON parse flow.
Each phase sends a prompt, parses the JSON response.
Execute decomposes into worker briefs and runs them via WorkerPool.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from master.adapters.base import (
    DesignResult,
    ExploreResult,
    ImplementResult,
    ModelAdapter,
    PlanResult,
    ReviewResult,
)
from master.inbox.manager import InboxManager

logger = logging.getLogger(__name__)


class SessionAdapter(ModelAdapter):
    """ModelAdapter wrapping the ACP pool-based prompt/JSON flow."""

    def __init__(
        self,
        *,
        pool,
        workers,
        inbox: InboxManager | None,
        task_id: str,
        model: str | None = None,
    ) -> None:
        super().__init__(inbox=inbox, task_id=task_id)
        self._pool = pool
        self._workers = workers
        self._model = model
        self._session_id: str | None = None
        self._worker_counter: int = 0

    async def _ensure_session(self, cwd: Path | None = None):
        if self._session_id is None:
            from master.core.enums import Role
            session = await self._pool.acquire(
                Role.PLANNER, task_id=self._task_id,
                cwd=cwd, model=self._model,
            )
            self._session_id = session.id

    async def _send(self, prompt: str) -> str:
        return await self._pool.send(self._session_id, prompt)

    def _parse_json(self, response: str, fallback: dict | None = None) -> dict:
        try:
            return json.loads(response)
        except json.JSONDecodeError:
            return fallback or {}

    async def explore(self, task_summary, *, cwd):
        await self._ensure_session(cwd)
        response = await self._send(
            f"Explore this: {task_summary}\n\n"
            f"Report only what you find. Do NOT propose solutions, plans, or next steps.\n"
            f"Just describe the current state.\n\n"
            f"FORMAT RULES:\n"
            f"- Use as few markdown ## sections as possible.\n"
            f"- Section headings: 1-2 words only (e.g. 'Structure', 'State', 'Gaps').\n"
            f"- No section may exceed 30 lines.\n"
            f"- Keep bullets short — one fact per bullet, max 1 line.\n"
            f"  Split long bullets into sub-bullets.\n"
            f"- No preamble before the first ## heading.\n"
            f"- Include relevant file paths and branch names.\n"
            f"- End with an 'Open questions' section if anything is unclear.\n"
        )
        return ExploreResult(summary=response, raw=response)

    async def design(self, task_summary, *, cwd):
        await self._ensure_session(cwd)
        response = await self._send(
            f"Design an approach for: {task_summary}\n\n"
            f"Propose approaches with tradeoffs. "
            f"If you need to ask the user questions, include them."
        )
        return DesignResult(summary=response, raw=response)

    async def plan(self, task_summary, *, cwd):
        await self._ensure_session(cwd)
        response = await self._send(
            f"Task: {task_summary}\n\n"
            f"Plan this task. Return JSON:\n"
            f'{{"already_done": bool, "reason": str, '
            f'"briefs": [{{"summary": str, "files": [str]}}]}}'
        )
        data = self._parse_json(
            response,
            {"already_done": False, "briefs": [{"summary": task_summary, "files": []}]},
        )
        return PlanResult(
            summary=response,
            briefs=data.get("briefs", []),
            already_done=data.get("already_done", False),
            reason=data.get("reason", ""),
            raw=response,
        )

    async def implement(self, plan_result, *, cwd):
        if not plan_result.briefs:
            return ImplementResult(success=True, summary="no work needed", files_changed=[])

        from master.core.entities import WorkerBrief, make_worker_id
        from master.core.utils import partition_by_conflict

        briefs = []
        for b in plan_result.briefs:
            briefs.append(WorkerBrief(
                worker_id=make_worker_id(self._task_id, self._worker_counter),
                task_id=self._task_id,
                summary=b.get("summary", ""),
                files=tuple(b.get("files", ())),
            ))
            self._worker_counter += 1

        parallel, serial = partition_by_conflict(briefs)

        results = []
        if parallel:
            spawned = [await self._workers.spawn(b, cwd) for b in parallel]
            results.extend(await asyncio.gather(
                *(self._workers.run(w, worktree_path=cwd) for w in spawned)))
        for brief in serial:
            w = await self._workers.spawn(brief, cwd)
            results.append(await self._workers.run(w, worktree_path=cwd))

        all_files = [f for r in results for f in r.files_changed]
        any_failed = any(not r.success for r in results)

        return ImplementResult(
            success=not any_failed,
            summary="; ".join(r.summary for r in results),
            files_changed=all_files,
            error="worker(s) failed" if any_failed else None,
        )

    async def review(self, result, *, cwd):
        await self._ensure_session(cwd)
        summary = (
            f"Worker results:\n"
            f"  Summary: {result.summary}\n"
            f"  Files: {result.files_changed}\n\n"
            f"Review these results. Return JSON:\n"
            f'{{"approved": bool, "issues": [str]}}'
        )
        response = await self._send(summary)
        data = self._parse_json(response, {"approved": True})
        return ReviewResult(
            approved=data.get("approved", True),
            issues=data.get("issues", []),
        )

    async def rework(self, issues: list[str], *, cwd):
        rework_plan = PlanResult(
            summary="rework",
            briefs=[{"summary": f"Fix: {issue}", "files": []} for issue in issues],
        )
        return await self.implement(rework_plan, cwd=cwd)

    async def send_feedback(self, message: str) -> None:
        """Send feedback directly to the active pool session."""
        if self._session_id:
            await self._pool.send(self._session_id, f"User feedback: {message}")

    async def shutdown(self):
        if self._session_id:
            from contextlib import suppress
            with suppress(Exception):
                await self._pool.release(self._session_id)
            self._session_id = None
