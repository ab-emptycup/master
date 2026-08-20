"""ModelAdapter ABC — adapts model backends for the planner's phase methods.

Five phases: explore, design, plan, execute, review.
run() walks a scope tuple, stopping on already_done or execution failure.
ask_user() bridges to InboxManager for user interaction.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from master.core.entities import Answer, Question
from master.inbox.manager import InboxManager


@dataclass(frozen=True, slots=True)
class ExploreResult:
    summary: str
    context: str = ""
    raw: str = ""


@dataclass(frozen=True, slots=True)
class DesignResult:
    summary: str
    decisions: list[str] = field(default_factory=list)
    spec: str = ""
    raw: str = ""


@dataclass(frozen=True, slots=True)
class PlanResult:
    summary: str
    briefs: list[dict] = field(default_factory=list)
    already_done: bool = False
    reason: str = ""
    raw: str = ""


@dataclass(frozen=True, slots=True)
class ImplementResult:
    success: bool
    summary: str
    files_changed: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ReviewResult:
    approved: bool
    issues: list[str] = field(default_factory=list)


class ModelAdapter(ABC):
    """Adapts a model backend for the planner's phase methods.

    Each adapter instance is per-task. The inbox bridge (ask_user) is
    set at creation and shared across all phases.
    """

    def __init__(self, *, inbox: InboxManager | None, task_id: str) -> None:
        self._inbox = inbox
        self._task_id = task_id

    async def ask_user(self, questions: list[Question]) -> list[Answer]:
        """Forward questions to the inbox and block until the user answers."""
        if not self._inbox:
            return []
        card_id = await self._inbox.create_card(self._task_id, questions)
        return await self._inbox.wait_for_answer(card_id)

    @abstractmethod
    async def explore(
        self, task_summary: str, task_kind: str, *, cwd: Path,
    ) -> ExploreResult:
        """Read code, understand the problem, gather context."""

    @abstractmethod
    async def design(
        self, task_summary: str, task_kind: str, *, cwd: Path,
    ) -> DesignResult:
        """Propose approaches, make decisions, involve user."""

    @abstractmethod
    async def plan(
        self, task_summary: str, task_kind: str, *, cwd: Path,
    ) -> PlanResult:
        """Concrete implementation steps."""

    @abstractmethod
    async def implement(
        self, plan_result: PlanResult, *, cwd: Path,
    ) -> ImplementResult:
        """Edit files, run tests, commit."""

    @abstractmethod
    async def review(
        self, result: ImplementResult, *, cwd: Path,
    ) -> ReviewResult:
        """Verify results — tests, lint, diff."""

    async def run(
        self,
        task_summary: str,
        task_kind: str,
        scope: tuple[str, ...],
        *,
        cwd: Path,
    ):
        """Walk scope phases in order, feeding output forward."""
        result = None
        plan_result = None

        for phase in scope:
            if phase == "explore":
                result = await self.explore(task_summary, task_kind, cwd=cwd)
            elif phase == "design":
                result = await self.design(task_summary, task_kind, cwd=cwd)
            elif phase == "plan":
                plan_result = await self.plan(task_summary, task_kind, cwd=cwd)
                result = plan_result
                if plan_result.already_done:
                    return result
            elif phase == "implement":
                if plan_result is None:
                    plan_result = PlanResult(summary=task_summary)
                result = await self.implement(plan_result, cwd=cwd)
                if not result.success:
                    return result
            elif phase == "review" and isinstance(result, ImplementResult):
                result = await self.review(result, cwd=cwd)

        return result

    async def shutdown(self) -> None:  # noqa: B027
        """Release resources. Override in subclasses if needed."""
