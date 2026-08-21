from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from master.adapters.base import (
    DesignResult,
    ExploreResult,
    ImplementResult,
    PlanResult,
)
from master.adapters.factory import create_adapter
from master.core.entities import Question, Task
from master.core.enums import VALID_TASK_TRANSITIONS, TaskStatus
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.worktree.manager import WorktreeManager

logger = __import__("logging").getLogger(__name__)

PHASE_ORDER = ("explore", "design", "plan", "implement", "review")


def _next_phase_options(completed_phase: str) -> list[tuple[str, str]]:
    """Return (label, phase) options available after completing a phase."""
    idx = PHASE_ORDER.index(completed_phase) if completed_phase in PHASE_ORDER else -1
    options = []
    remaining = PHASE_ORDER[idx + 1:]
    labels = {
        "design": "Design a solution",
        "plan": "Plan implementation",
        "implement": "Implement a fix",
        "review": "Review changes",
    }
    for phase in remaining:
        if phase in labels:
            options.append((labels[phase], phase))
    options.append(("Explore further", "explore"))
    options.append(("Done", "done"))
    return options


@dataclass(frozen=True, slots=True)
class TaskResult:
    task_id: str
    success: bool
    summary: str
    files_changed: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class ProjectConfig:
    name: str
    path: Path
    aliases: tuple[str, ...] = ()
    max_workers: int = 4


class Planner:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        worktrees: WorktreeManager,
        inbox: InboxManager,
        project: ProjectConfig,
        *,
        backend: str | None = None,
        model: str | None = None,
        pool=None,
        workers=None,
    ) -> None:
        self._store = store
        self._bus = bus
        self._worktrees = worktrees
        self._inbox = inbox
        self._project = project
        self._backend = backend
        self._model = model
        self._pool = pool
        self._workers = workers
        self._worktree_path: Path | None = None

    async def run(self, task: Task) -> TaskResult:
        """Run a task through its scope phases using a ModelAdapter."""
        if not self._backend:
            raise ValueError("backend is required — legacy pool path removed")

        adapter = create_adapter(
            self._backend,
            model=self._model,
            inbox=self._inbox,
            task_id=task.id,
            pool=self._pool,
            workers=self._workers,
        )
        try:
            await self._set_status(task.id, TaskStatus.PLANNING)

            base_ref = task.target_ref or "HEAD"
            wt_path = await self._worktrees.create(
                self._project.path, task.id, base_ref=base_ref,
            )
            self._worktree_path = wt_path
            await self._store.execute(
                "UPDATE tasks SET worktree_path = ? WHERE id = ?",
                (str(wt_path), task.id),
            )

            plan_result = None
            result = None

            for phase in task.scope:
                if phase == "explore":
                    await self._bus.emit(EventType.RESEARCH_STARTED, task_id=task.id)
                    result = await adapter.explore(task.summary, cwd=wt_path)
                    await self._bus.emit(EventType.RESEARCH_COMPLETE, task_id=task.id)

                elif phase == "design":
                    result = await adapter.design(task.summary, cwd=wt_path)

                elif phase == "plan":
                    result = await adapter.plan(task.summary, cwd=wt_path)
                    plan_result = result
                    if result.already_done:
                        await self._set_status(task.id, TaskStatus.DONE)
                        await self._bus.emit(
                            EventType.TASK_COMPLETED, task_id=task.id,
                            data={"already_done": True, "reason": result.reason},
                        )
                        return TaskResult(
                            task_id=task.id, success=True,
                            summary=result.reason,
                        )
                    await self._bus.emit(
                        EventType.PLAN_CREATED, task_id=task.id,
                        data={"briefs": len(result.briefs)},
                    )

                elif phase == "implement":
                    await self._set_status(task.id, TaskStatus.RUNNING)
                    if plan_result is None:
                        plan_result = PlanResult(summary=task.summary)
                    result = await adapter.implement(plan_result, cwd=wt_path)
                    if not result.success:
                        await self._set_status(task.id, TaskStatus.FAILED)
                        await self._bus.emit(
                            EventType.TASK_FAILED, task_id=task.id,
                            data={"error": result.error or "execution failed"},
                        )
                        return TaskResult(
                            task_id=task.id, success=False,
                            summary="", error=result.error,
                        )

                elif phase == "review":
                    if not isinstance(result, ImplementResult) or not result.success:
                        continue
                    approved = False
                    for attempt in range(3):
                        await self._set_status(task.id, TaskStatus.REVIEWING)
                        await self._bus.emit(EventType.REVIEW_STARTED, task_id=task.id)
                        review = await adapter.review(result, cwd=wt_path)
                        if review.approved:
                            await self._bus.emit(EventType.REVIEW_PASSED, task_id=task.id)
                            approved = True
                            break
                        await self._bus.emit(
                            EventType.REVIEW_FAILED, task_id=task.id,
                            data={"findings": review.issues},
                        )
                        if attempt < 2:
                            await self._set_status(task.id, TaskStatus.RUNNING)
                            result = await adapter.rework(review.issues, cwd=wt_path)
                            if not result.success:
                                break

                    if not approved or not result.success:
                        error = (
                            "review not approved after 3 attempts"
                            if not approved
                            else (result.error or "rework failed")
                        )
                        await self._set_status(task.id, TaskStatus.FAILED)
                        await self._bus.emit(
                            EventType.TASK_FAILED, task_id=task.id,
                            data={"error": error},
                        )
                        return TaskResult(
                            task_id=task.id, success=False,
                            summary="", error=error,
                        )

            # Scope exhausted with only explore/design result
            if isinstance(result, (ExploreResult, DesignResult)):
                last_phase = task.scope[-1] if task.scope else "explore"
                next_action = await self._ask_scope_expansion(
                    task, last_phase, result.summary,
                )
                if next_action and next_action != "done":
                    idx = (
                        PHASE_ORDER.index(next_action)
                        if next_action in PHASE_ORDER else -1
                    )
                    new_phases = (
                        ("explore",) if next_action == "explore"
                        else (PHASE_ORDER[idx:] if idx >= 0 else ())
                    )
                    if new_phases:
                        await self._store.execute(
                            "UPDATE tasks SET scope = ? WHERE id = ?",
                            (",".join(task.scope + new_phases), task.id),
                        )
                        for phase in new_phases:
                            if phase == "explore":
                                result = await adapter.explore(task.summary, cwd=wt_path)
                            elif phase == "design":
                                result = await adapter.design(task.summary, cwd=wt_path)
                            elif phase == "plan":
                                result = await adapter.plan(task.summary, cwd=wt_path)
                                plan_result = result
                            elif phase == "implement":
                                await self._set_status(task.id, TaskStatus.RUNNING)
                                if plan_result is None:
                                    plan_result = PlanResult(summary=task.summary)
                                result = await adapter.implement(plan_result, cwd=wt_path)
                            elif phase == "review":
                                if isinstance(result, ImplementResult) and result.success:
                                    await self._set_status(task.id, TaskStatus.REVIEWING)
                                    review = await adapter.review(result, cwd=wt_path)
                                    if review.approved:
                                        await self._bus.emit(
                                            EventType.REVIEW_PASSED, task_id=task.id,
                                        )

                if not isinstance(result, ImplementResult):
                    # Ensure valid transition path to DONE
                    row = await self._store.fetch_one(
                        "SELECT status FROM tasks WHERE id = ?", (task.id,),
                    )
                    current = TaskStatus(row["status"]) if row else None
                    if current == TaskStatus.RUNNING:
                        await self._set_status(task.id, TaskStatus.REVIEWING)
                    await self._set_status(task.id, TaskStatus.DONE)
                    await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id)
                    return TaskResult(
                        task_id=task.id, success=True, summary=result.summary,
                    )

            # Integration
            files = (
                result.files_changed if isinstance(result, ImplementResult) else []
            )
            if files:
                # Ensure we pass through REVIEWING before INTEGRATING
                row = await self._store.fetch_one(
                    "SELECT status FROM tasks WHERE id = ?", (task.id,),
                )
                current = TaskStatus(row["status"]) if row else None
                if current and current != TaskStatus.REVIEWING:
                    await self._set_status(task.id, TaskStatus.REVIEWING)
                await self._set_status(task.id, TaskStatus.INTEGRATING)
                await self._integrate(task)
            else:
                # No files — ensure we can reach DONE
                row = await self._store.fetch_one(
                    "SELECT status FROM tasks WHERE id = ?", (task.id,),
                )
                current = TaskStatus(row["status"]) if row else None
                if current == TaskStatus.RUNNING:
                    await self._set_status(task.id, TaskStatus.REVIEWING)

            await self._set_status(task.id, TaskStatus.DONE)
            await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id)
            return TaskResult(
                task_id=task.id, success=True,
                summary=getattr(result, "summary", "done"),
                files_changed=files,
            )

        except asyncio.CancelledError:
            try:
                await self._set_status(task.id, TaskStatus.CANCELLED)
                await self._bus.emit(EventType.TASK_CANCELLED, task_id=task.id)
            except Exception:
                pass
            raise
        except BaseException as exc:
            error_msg = str(exc) or f"{type(exc).__name__}: session timed out"
            await self._set_status(task.id, TaskStatus.FAILED)
            await self._bus.emit(
                EventType.TASK_FAILED, task_id=task.id,
                data={"error": error_msg},
            )
            return TaskResult(
                task_id=task.id, success=False, summary="", error=error_msg,
            )
        finally:
            await adapter.shutdown()
            if self._worktree_path and self._worktree_path.exists():
                row = await self._store.fetch_one(
                    "SELECT status FROM tasks WHERE id = ?", (task.id,),
                )
                if row and row["status"] == TaskStatus.FAILED.value:
                    try:
                        await self._worktrees.cleanup(
                            task.id,
                            project_path=self._project.path,
                            worktree_path=self._worktree_path,
                        )
                    except Exception:
                        pass

    async def _integrate(self, task: Task) -> None:
        row = await self._store.fetch_one(
            "SELECT worktree_path, target_ref FROM tasks WHERE id = ?", (task.id,),
        )
        if row and row["worktree_path"]:
            wt_path = Path(row["worktree_path"])
            target_ref = row.get("target_ref")
            # Commit any uncommitted changes the worker left behind
            from master.worktree.manager import run_git
            try:
                status = await run_git("status", "--porcelain", cwd=wt_path)
                if status.strip():
                    await run_git("add", "-A", cwd=wt_path)
                    await run_git(
                        "commit", "-m", f"chore: auto-commit for task {task.id}",
                        cwd=wt_path,
                    )
            except (RuntimeError, OSError):
                pass

            if target_ref:
                merge_target = await self._worktrees.resolve_worktree(
                    self._project.path, target_ref,
                )
                if not merge_target:
                    raise RuntimeError(f"worktree for branch {target_ref!r} not found")
                onto = target_ref
            else:
                merge_target = self._project.path
                onto = await self._worktrees._detect_parent_branch(self._project.path)

            rebase_result = await self._worktrees.rebase(wt_path, task.id, onto=onto)
            if not rebase_result.success:
                raise RuntimeError(f"rebase failed: {rebase_result.conflicts}")

            await self._worktrees.fast_forward(merge_target, wt_path, task.id)

            # Verify merge landed before cleaning up
            try:
                wt_head = await run_git("rev-parse", "HEAD", cwd=wt_path)
                parent_head = await run_git("rev-parse", "HEAD", cwd=merge_target)
                await run_git(
                    "merge-base", "--is-ancestor", wt_head, parent_head,
                    cwd=merge_target,
                )
            except RuntimeError as exc:
                raise RuntimeError(
                    f"merge verification failed; worktree preserved at {wt_path}"
                ) from exc
            except (OSError, FileNotFoundError):
                pass
            await self._worktrees.cleanup(
                task.id, project_path=self._project.path, worktree_path=wt_path,
            )

    async def _ask_scope_expansion(
        self, task: Task, last_phase: str, summary: str,
    ) -> str | None:
        """Ask the user what to do next after scope is exhausted."""
        options = _next_phase_options(last_phase)
        questions = [
            Question(
                text=f"Task completed the '{last_phase}' phase. What next?",
                options=tuple(label for label, _ in options),
                recommended=len(options) - 1,  # "Done" is last
            ),
        ]
        try:
            await self._set_status(task.id, TaskStatus.WAITING)
            card_id = await self._inbox.create_card(task.id, questions)
            answers = await self._inbox.wait_for_answer(card_id)
            await self._set_status(task.id, TaskStatus.RUNNING)
            if answers and answers[0].selected_option is not None:
                selected = answers[0].selected_option
                if selected < len(options):
                    return options[selected][1]
            return "done"
        except Exception:
            return "done"

    async def _set_status(self, task_id: str, status: TaskStatus) -> None:
        row = await self._store.fetch_one(
            "SELECT status FROM tasks WHERE id = ?", (task_id,),
        )
        if row:
            current = TaskStatus(row["status"])
            if current == status:
                return
            allowed = VALID_TASK_TRANSITIONS.get(current, set())
            if status not in allowed:
                raise ValueError(
                    f"invalid transition: {current.value} → {status.value}"
                )
        await self._store.execute(
            "UPDATE tasks SET status = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (status.value, task_id),
        )
