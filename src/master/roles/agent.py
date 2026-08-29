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


import re


def _brief_to_questions(brief: str) -> list[Question]:
    """Parse markdown brief into Question tabs (one per ## section).

    Each section becomes a display-only question with the section body
    as descriptions and no selectable options — just a notes field.
    """
    sections: list[tuple[str, str]] = []
    current_title = ""
    current_lines: list[str] = []

    for line in brief.split("\n"):
        heading = re.match(r"^#{1,3}\s+(.+)$", line)
        if heading:
            if current_title or current_lines:
                sections.append((current_title, "\n".join(current_lines).strip()))
            current_title = heading.group(1).strip()
            current_lines = []
        else:
            current_lines.append(line)

    if current_title or current_lines:
        sections.append((current_title, "\n".join(current_lines).strip()))

    # Collapse into as few sections as possible, respecting 30-line cap
    questions = []
    for title, body in sections:
        if not title and not body:
            continue
        # Skip untitled preamble (agent throat-clearing before first heading)
        if not title:
            continue
        lines = body.split("\n") if body else []
        if len(lines) > 30:
            lines = lines[:30]
            lines.append("… (truncated)")
        questions.append(Question(
            text=title,
            options=(),
            descriptions=(("\n".join(lines)),) if lines else (),
        ))
    return questions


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
    cli: str | None = None
    bootstrap: str | None = None


class Agent:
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
        self._adapter = None
        self._tokens_flushed: tuple[int, int] = (0, 0)

    async def _flush_tokens(self, adapter, task_id: str) -> None:
        """Persist the adapter's token spend since the last flush.

        Telemetry must never fail a task, so every error here is swallowed.
        """
        try:
            inp, out = (int(v) for v in adapter.tokens())
            delta_in = inp - self._tokens_flushed[0]
            delta_out = out - self._tokens_flushed[1]
            if delta_in <= 0 and delta_out <= 0:
                return
            await self._store.execute(
                "UPDATE tasks SET input_tokens = input_tokens + ?, "
                "output_tokens = output_tokens + ? WHERE id = ?",
                (max(0, delta_in), max(0, delta_out), task_id),
            )
            self._tokens_flushed = (inp, out)
        except Exception:
            logger.debug("token flush failed for task %s", task_id, exc_info=True)

    async def _run_phases(self, adapter, phases, task, wt_path, plan_result=None):
        """Walk scope phases, flushing token spend even on early return or failure."""
        try:
            return await self._walk_phases(
                adapter, phases, task, wt_path, plan_result,
            )
        finally:
            await self._flush_tokens(adapter, task.id)

    async def _walk_phases(self, adapter, phases, task, wt_path, plan_result=None):
        """Walk scope phases, calling adapter methods with events and status transitions."""
        result = None
        for phase in phases:
            if phase == "explore":
                await self._bus.emit(EventType.RESEARCH_STARTED, task_id=task.id)
                result = await adapter.explore(task.summary, cwd=wt_path)
                await self._bus.emit(
                    EventType.RESEARCH_BRIEF, task_id=task.id,
                    data={"brief": result.summary},
                )
                await self._bus.emit(EventType.RESEARCH_COMPLETE, task_id=task.id)
            elif phase == "design":
                result = await adapter.design(task.summary, cwd=wt_path)
            elif phase == "plan":
                result = await adapter.plan(task.summary, cwd=wt_path)
                plan_result = result
                if result.already_done:
                    return result, plan_result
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
                    return result, plan_result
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
                    result = ImplementResult(success=False, summary="", error=error)
                    return result, plan_result
            await self._flush_tokens(adapter, task.id)
        return result, plan_result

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
        self._adapter = adapter
        self._tokens_flushed = (0, 0)

        async def _on_tool_use():
            await self._flush_tokens(adapter, task.id)

        if hasattr(adapter, "on_activity"):
            adapter.on_activity = _on_tool_use
        try:
            await self._set_status(task.id, TaskStatus.PLANNING)

            base_ref = task.target_ref or "HEAD"
            wt_path = await self._worktrees.create(
                self._project.path, task.id, base_ref=base_ref,
                project_name=self._project.name,
                cli=self._project.cli,
                bootstrap=self._project.bootstrap,
            )
            self._worktree_path = wt_path
            await self._store.execute(
                "UPDATE tasks SET worktree_path = ? WHERE id = ?",
                (str(wt_path), task.id),
            )

            result, plan_result = await self._run_phases(
                adapter, task.scope, task, wt_path,
            )

            # already_done early return
            if isinstance(result, PlanResult) and result.already_done:
                await self._set_status(task.id, TaskStatus.DONE)
                await self._bus.emit(
                    EventType.TASK_COMPLETED, task_id=task.id,
                    data={"already_done": True, "reason": result.reason},
                )
                return TaskResult(
                    task_id=task.id, success=True, summary=result.reason,
                )

            # Implementation failure early return
            if isinstance(result, ImplementResult) and not result.success:
                await self._set_status(task.id, TaskStatus.FAILED)
                await self._bus.emit(
                    EventType.TASK_FAILED, task_id=task.id,
                    data={"error": result.error or "execution failed"},
                )
                return TaskResult(
                    task_id=task.id, success=False,
                    summary="", error=result.error,
                )

            # Loop: keep asking what to do while result is explore/design
            while isinstance(result, (ExploreResult, DesignResult)):
                last_phase = task.scope[-1] if task.scope else "explore"
                next_action = await self._ask_scope_expansion(
                    task, last_phase, result.summary,
                )
                if not next_action or next_action == "done":
                    break
                idx = (
                    PHASE_ORDER.index(next_action)
                    if next_action in PHASE_ORDER else -1
                )
                new_phases = (
                    ("explore",) if next_action == "explore"
                    else (PHASE_ORDER[idx:] if idx >= 0 else ())
                )
                if not new_phases:
                    break
                await self._store.execute(
                    "UPDATE tasks SET scope = ? WHERE id = ?",
                    (",".join(task.scope + new_phases), task.id),
                )
                result, plan_result = await self._run_phases(
                    adapter, new_phases, task, wt_path, plan_result,
                )

                if isinstance(result, ImplementResult) and not result.success:
                    await self._set_status(task.id, TaskStatus.FAILED)
                    await self._bus.emit(
                        EventType.TASK_FAILED, task_id=task.id,
                        data={"error": result.error or "execution failed"},
                    )
                    return TaskResult(
                        task_id=task.id, success=False,
                        summary="", error=result.error,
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
                row = await self._store.fetch_one(
                    "SELECT status FROM tasks WHERE id = ?", (task.id,),
                )
                current = TaskStatus(row["status"]) if row else None
                if current and current != TaskStatus.REVIEWING:
                    await self._set_status(task.id, TaskStatus.REVIEWING)
                await self._set_status(task.id, TaskStatus.INTEGRATING)
                await self._integrate(task)
            else:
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
        """Present brief, then ask what to do next. Two-step flow."""
        try:
            await self._set_status(task.id, TaskStatus.WAITING)

            # Step 1: Present the brief for review
            brief_questions = _brief_to_questions(summary)
            if brief_questions:
                brief_card = await self._inbox.create_card(
                    task.id, brief_questions, context="Review the findings, add notes if needed.",
                )
                brief_answers = await self._inbox.wait_for_answer(brief_card)

                # Forward user notes as feedback so the next phase sees them
                user_notes = [
                    a.clarification for a in brief_answers
                    if a.clarification and a.clarification.strip()
                ]
                if user_notes and self._adapter:
                    self._adapter.send_feedback(
                        "User notes on the brief:\n"
                        + "\n".join(f"- {n}" for n in user_notes),
                    )

            # Step 2: Ask what to do next
            options = _next_phase_options(last_phase)
            explore_idx = next(
                (i for i, (_, phase) in enumerate(options) if phase == "explore"),
                0,
            )
            action_card = await self._inbox.create_card(task.id, [
                Question(
                    text="What next?",
                    options=tuple(label for label, _ in options),
                    recommended=explore_idx,
                    label="Next",
                ),
            ])
            answers = await self._inbox.wait_for_answer(action_card)

            await self._set_status(task.id, TaskStatus.RUNNING)
            if answers and answers[0].selected_option is not None:
                selected = answers[0].selected_option
                if selected < len(options):
                    return options[selected][1]
            return "done"
        except Exception:
            return "done"

    async def send_feedback(self, message: str) -> None:
        if self._adapter:
            self._adapter.send_feedback(message)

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
