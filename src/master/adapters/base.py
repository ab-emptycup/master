"""ModelAdapter ABC — adapts model backends for the planner's phase methods.

Five phases: explore, design, plan, execute, review. rework() re-implements
to address review findings. ask_user() bridges to InboxManager for
user interaction. Scope-walking lives in the planner (see roles/planner.py).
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
        self._pending_feedback: list[str] = []

    def send_feedback(self, message: str) -> None:
        """Queue user feedback to be delivered to the running agent."""
        self._pending_feedback.append(message)

    async def ask_user(self, questions: list[Question]) -> list[Answer]:
        """Forward questions to the inbox and block until the user answers."""
        if not self._inbox:
            return []
        card_id = await self._inbox.create_card(self._task_id, questions)
        return await self._inbox.wait_for_answer(card_id)

    @abstractmethod
    async def explore(
        self, task_summary: str, *, cwd: Path,
    ) -> ExploreResult:
        """Read code, understand the problem, gather context."""

    @abstractmethod
    async def design(
        self, task_summary: str, *, cwd: Path,
    ) -> DesignResult:
        """Propose approaches, make decisions, involve user."""

    @abstractmethod
    async def plan(
        self, task_summary: str, *, cwd: Path,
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

    @abstractmethod
    async def rework(
        self, issues: list[str], *, cwd: Path,
    ) -> ImplementResult:
        """Re-implement to address review findings. Adapter-specific."""

    def tokens(self) -> tuple[int, int]:
        """Cumulative (input, output) tokens for this task.

        Adapters whose spend is already persisted elsewhere return (0, 0).
        """
        return (0, 0)

    async def shutdown(self) -> None:  # noqa: B027
        """Release resources. Override in subclasses if needed."""
