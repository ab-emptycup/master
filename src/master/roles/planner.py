from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from master.adapters.base import (
    DesignResult,
    ImplementResult,
    ExploreResult,
    PlanResult,
    ReviewResult,
)
from master.adapters.factory import create_adapter
from master.core.enums import EscalationType, Role, TaskStatus, VALID_TASK_TRANSITIONS, WorkerStatus
from master.core.entities import Answer, Question, Task, WorkerBrief, make_worker_id
from master.core.utils import partition_by_conflict
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.roles.worker import WorkerPool, WorkerResult
from master.sessions.pool import SessionPool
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
        pool: SessionPool | None = None,
        workers: WorkerPool | None = None,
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
        self._session_id: str | None = None
        self._worktree_path: Path | None = None
        self._worker_session_ids: list[str] = []

    async def run(self, task: Task) -> TaskResult:
        if self._backend:
            return await self._run_with_adapter(task)
        return await self._run_legacy(task)

    async def _walk_scope(
        self,
        adapter,
        task_summary: str,
        scope: tuple[str, ...],
        *,
        cwd: Path,
    ):
        """Walk scope phases in order, calling each phase method directly.

        Temporary bridge replacing the removed ModelAdapter.run() (Task 2).
        Task 4 will rewrite _run_with_adapter entirely.
        """
        result = None
        plan_result = None
        for phase in scope:
            if phase == "explore":
                result = await adapter.explore(task_summary, cwd=cwd)
            elif phase == "design":
                result = await adapter.design(task_summary, cwd=cwd)
            elif phase == "plan":
                result = await adapter.plan(task_summary, cwd=cwd)
                plan_result = result
                if result.already_done:
                    break
            elif phase == "implement":
                if plan_result is None:
                    plan_result = PlanResult(summary=task_summary)
                result = await adapter.implement(plan_result, cwd=cwd)
                if not result.success:
                    break
            elif phase == "review":
                if isinstance(result, ImplementResult):
                    result = await adapter.review(result, cwd=cwd)
        return result

    async def _run_with_adapter(self, task: Task) -> TaskResult:
        """New path: use ModelAdapter for all phases."""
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

            # Create worktree before any LLM calls
            base_ref = task.target_ref or "HEAD"
            wt_path = await self._worktrees.create(
                self._project.path, task.id, base_ref=base_ref,
            )
            self._worktree_path = wt_path
            await self._store.execute(
                "UPDATE tasks SET worktree_path = ? WHERE id = ?",
                (str(wt_path), task.id),
            )

            await self._set_status(task.id, TaskStatus.RUNNING)

            result = await self._walk_scope(
                adapter, task.summary, task.scope, cwd=wt_path,
            )

            # Handle result based on type
            if isinstance(result, PlanResult) and result.already_done:
                await self._set_status(task.id, TaskStatus.REVIEWING)
                await self._set_status(task.id, TaskStatus.DONE)
                await self._bus.emit(
                    EventType.TASK_COMPLETED, task_id=task.id,
                    data={"already_done": True, "reason": result.reason},
                )
                return TaskResult(
                    task_id=task.id, success=True, summary=result.reason,
                )

            if isinstance(result, (ExploreResult, DesignResult)):
                # Scope exhausted — ask user what's next
                last_phase = task.scope[-1] if task.scope else "explore"
                next_action = await self._ask_scope_expansion(
                    task, last_phase, result.summary,
                )
                if next_action and next_action != "done":
                    # Expand scope and continue
                    idx = PHASE_ORDER.index(next_action) if next_action in PHASE_ORDER else -1
                    if next_action == "explore":
                        new_phases = ("explore",)
                    elif idx >= 0:
                        new_phases = PHASE_ORDER[idx:]
                    else:
                        new_phases = ()
                    if new_phases:
                        expanded_scope = task.scope + new_phases
                        await self._store.execute(
                            "UPDATE tasks SET scope = ? WHERE id = ?",
                            (",".join(expanded_scope), task.id),
                        )
                        continued = await self._walk_scope(
                            adapter, task.summary, new_phases, cwd=wt_path,
                        )
                        # Re-check the continued result
                        if isinstance(continued, ImplementResult):
                            result = continued
                        elif isinstance(continued, (ExploreResult, DesignResult)):
                            # Still no implementation — mark done
                            pass
                        else:
                            result = continued

                # If we didn't expand to implement, mark done
                if not isinstance(result, ImplementResult):
                    await self._set_status(task.id, TaskStatus.REVIEWING)
                    await self._set_status(task.id, TaskStatus.DONE)
                    await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id)
                    return TaskResult(
                        task_id=task.id, success=True, summary=result.summary,
                    )

            if isinstance(result, ImplementResult) and not result.success:
                error_msg = result.error or "execution failed"
                await self._set_status(task.id, TaskStatus.FAILED)
                await self._bus.emit(
                    EventType.TASK_FAILED, task_id=task.id,
                    data={"error": error_msg},
                )
                return TaskResult(
                    task_id=task.id, success=False, summary="", error=error_msg,
                )

            # Success with file changes — integrate
            files = (
                result.files_changed
                if isinstance(result, ImplementResult)
                else []
            )
            if files:
                await self._set_status(task.id, TaskStatus.REVIEWING)
                await self._bus.emit(EventType.REVIEW_PASSED, task_id=task.id)
                await self._set_status(task.id, TaskStatus.INTEGRATING)
                await self._integrate(task)

            if not files:
                # No integration needed — go through reviewing to done
                await self._set_status(task.id, TaskStatus.REVIEWING)
            await self._set_status(task.id, TaskStatus.DONE)
            await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id)

            summary = result.summary if hasattr(result, "summary") else "done"
            return TaskResult(
                task_id=task.id, success=True,
                summary=summary, files_changed=files,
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

    async def _run_legacy(self, task: Task) -> TaskResult:
        """Legacy path: direct pool calls (ACP compatibility)."""
        try:
            await self._set_status(task.id, TaskStatus.PLANNING)

            session = await self._pool.acquire(Role.PLANNER, task_id=task.id, model=self._model)
            self._session_id = session.id
            await self._store.execute(
                "UPDATE tasks SET planner_session = ?, "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
                (session.id, task.id),
            )

            # Phase 1: Research
            plan = await self._research_and_plan(task)

            if plan.get("already_done"):
                reason = plan.get("reason", "already implemented")
                await self._bus.emit(
                    EventType.TASK_COMPLETED, task_id=task.id,
                    data={"already_done": True, "reason": reason},
                )
                await self._set_status(task.id, TaskStatus.DONE)
                return TaskResult(task_id=task.id, success=True, summary=reason)

            # Research tasks: no worktree, no merge
            if "implement" not in task.scope:
                await self._set_status(task.id, TaskStatus.RUNNING)
                result = await self._research_execute(task)
                await self._set_status(task.id, TaskStatus.REVIEWING)
                await self._review_findings(task, result)
                await self._set_status(task.id, TaskStatus.DONE)
                await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id)
                return result

            # Create worktree for all code paths
            base_ref = task.target_ref or "HEAD"
            wt_path = await self._worktrees.create(
                self._project.path, task.id, base_ref=base_ref,
            )
            self._worktree_path = wt_path
            await self._store.execute(
                "UPDATE tasks SET worktree_path = ? WHERE id = ?",
                (str(wt_path), task.id),
            )

            if plan.get("self_execute"):
                result = await self._self_execute(task, plan, wt_path)
                await self._set_status(task.id, TaskStatus.REVIEWING)
                await self._bus.emit(
                    EventType.PLANNER_SELF_EXECUTED, task_id=task.id,
                    data={"summary": result.summary, "files": result.files_changed},
                )
            else:
                if plan.get("questions"):
                    await self._gather_input(task, plan["questions"])

                await self._set_status(task.id, TaskStatus.RUNNING)
                briefs = plan.get("briefs", [])

                await self._bus.emit(
                    EventType.PLAN_CREATED, task_id=task.id,
                    data={"briefs": len(briefs), "choices": plan.get("choices", [])},
                )

                results = await self._execute_workers(task, briefs, wt_path)
                self._worker_session_ids.extend(
                    r.session_id for r in results if r.session_id
                )

                # Phase 5: Review
                await self._set_status(task.id, TaskStatus.REVIEWING)
                review = await self._review(task, results)

                if review.get("issues"):
                    await self._bus.emit(
                        EventType.REVIEW_FAILED, task_id=task.id,
                        data={"findings": review["issues"]},
                    )
                    await self._bus.emit(
                        EventType.REWORK_REQUESTED, task_id=task.id,
                        data={"findings": review["issues"]},
                    )
                    await self._set_status(task.id, TaskStatus.RUNNING)
                    rework_results = await self._rework(task, results, review["issues"], wt_path)
                    results = rework_results
                    await self._set_status(task.id, TaskStatus.REVIEWING)

                await self._bus.emit(EventType.REVIEW_PASSED, task_id=task.id)

                all_files = [f for r in results for f in r.files_changed]
                if not all_files and results and "implement" in task.scope:
                    error_msg = "workers changed no files — task incomplete"
                    await self._set_status(task.id, TaskStatus.FAILED)
                    await self._bus.emit(
                        EventType.TASK_FAILED, task_id=task.id,
                        data={"error": error_msg},
                    )
                    return TaskResult(
                        task_id=task.id, success=False,
                        summary="", error=error_msg,
                    )

                result = TaskResult(
                    task_id=task.id,
                    success=True,
                    summary=f"completed {len(results)} subtasks",
                    files_changed=all_files,
                )

            # Phase 6: Integrate
            await self._set_status(task.id, TaskStatus.INTEGRATING)
            await self._integrate(task)
            await self._set_status(task.id, TaskStatus.DONE)
            await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id)

            return result

        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError):
                try:
                    await self._set_status(task.id, TaskStatus.CANCELLED)
                    await self._bus.emit(
                        EventType.TASK_CANCELLED, task_id=task.id,
                    )
                except Exception:
                    pass
                raise  # re-raise so asyncio cancellation propagates
            await self._set_status(task.id, TaskStatus.FAILED)
            error_msg = str(exc) or f"{type(exc).__name__}: session timed out"
            await self._bus.emit(
                EventType.TASK_FAILED, task_id=task.id,
                data={"error": error_msg},
            )
            return TaskResult(
                task_id=task.id, success=False,
                summary="", error=error_msg,
            )
        finally:
            for wid in self._worker_session_ids:
                await self._pool.release(wid)
            if self._session_id:
                await self._pool.release(self._session_id)
            # Clean up worktree on pre-integration failure only
            # Integration failures preserve worktree so work can be recovered
            if self._worktree_path and self._worktree_path.exists():
                row = await self._store.fetch_one(
                    "SELECT status FROM tasks WHERE id = ?", (task.id,),
                )
                if row and row["status"] == TaskStatus.FAILED.value:
                    wt_has_commits = False
                    try:
                        from master.worktree.manager import run_git
                        parent = await self._worktrees._detect_parent_branch(self._project.path)
                        log = await run_git("log", "--oneline", f"{parent}..HEAD", cwd=self._worktree_path)
                        wt_has_commits = bool(log.strip())
                    except Exception:
                        pass
                    if wt_has_commits:
                        logger.warning(
                            "preserving worktree %s for task %s with unmerged commits",
                            self._worktree_path, task.id,
                        )
                        await self._bus.emit(
                            EventType.TASK_FAILED, task_id=task.id,
                            data={"reason": "unmerged commits preserved — recover manually"},
                        )
                        return
                    try:
                        await self._worktrees.cleanup(
                            task.id,
                            project_path=self._project.path,
                            worktree_path=self._worktree_path,
                        )
                    except Exception:
                        pass

    async def _research_and_plan(self, task: Task) -> dict:
        await self._bus.emit(EventType.RESEARCH_STARTED, task_id=task.id)
        prompt = (
            f"Task: {task.summary}\n"
            f"Kind: {task.summary}\n"
            f"Project: {task.project}\n\n"
            f"Research and plan this task. Return JSON:\n"
            f'{{"already_done": bool, "reason": str, '
            f'"self_execute": bool, "briefs": [{{"summary": str, "files": [str]}}], '
            f'"questions": [{{"text": str, "options": [str], "recommended": int}}], '
            f'"choices": [str]}}\n'
            f"Set already_done=true with a reason if the task is already implemented."
        )
        response = await self._pool.send(self._session_id, prompt)
        await self._bus.emit(EventType.RESEARCH_COMPLETE, task_id=task.id)

        try:
            return json.loads(response)
        except json.JSONDecodeError:
            return {"self_execute": False, "briefs": [{"summary": task.summary, "files": []}]}

    async def _research_execute(self, task: Task) -> TaskResult:
        prompt = (
            f"Research task: {task.summary}\n"
            f"Project: {task.project}\n\n"
            f"Investigate this topic. Return JSON:\n"
            f'{{"findings": "<your findings>", "summary": "<one-line summary>"}}'
        )
        response = await self._pool.send(self._session_id, prompt)
        try:
            data = json.loads(response)
        except json.JSONDecodeError:
            data = {"findings": response, "summary": response[:80]}
        return TaskResult(
            task_id=task.id, success=True,
            summary=data.get("summary", "research complete"),
        )

    async def _review_findings(self, task: Task, result: TaskResult) -> dict:
        prompt = (
            f"Review research findings:\n{result.summary}\n"
            f"Return JSON: {{\"approved\": bool, \"issues\": [str]}}"
        )
        response = await self._pool.send(self._session_id, prompt)
        try:
            return json.loads(response)
        except json.JSONDecodeError:
            return {"approved": True}

    async def _self_execute(self, task: Task, plan: dict, wt_path: Path) -> TaskResult:
        session = await self._pool.acquire(
            Role.PLANNER, task_id=task.id, cwd=wt_path, model=self._model,
        )
        self._worker_session_ids.append(session.id)
        prompt = (
            f"Self-execute this trivial change:\n{task.summary}\n"
            f"Run tests and lint when done.\n"
            f"Stage all changes with git add -A and commit with a clear message.\n"
            f"Return JSON: {{\"summary\": str, \"files\": [str]}}"
        )
        response = await self._pool.send(session.id, prompt)
        try:
            data = json.loads(response)
        except json.JSONDecodeError:
            data = {"summary": response, "files": []}
        return TaskResult(
            task_id=task.id, success=True,
            summary=data.get("summary", ""),
            files_changed=data.get("files", []),
        )

    async def _gather_input(self, task: Task, raw_questions: list[dict]) -> None:
        questions = [
            Question(
                text=q["text"],
                options=tuple(q.get("options", ())),
                recommended=q.get("recommended", 0),
                followups=q.get("followups", {}),
            )
            for q in raw_questions
        ]
        # Save current status and enter WAITING
        row = await self._store.fetch_one(
            "SELECT status FROM tasks WHERE id = ?", (task.id,),
        )
        previous_status = TaskStatus(row["status"]) if row else TaskStatus.PLANNING
        await self._set_status(task.id, TaskStatus.WAITING)

        card_id = await self._inbox.create_card(task.id, questions)
        answers = await self._inbox.wait_for_answer(card_id, timeout=600)

        # Restore previous status
        await self._set_status(task.id, previous_status)

        # Feed answers back to the planner session for context
        if answers:
            answer_text = ", ".join(
                f"Q{a.question_index}: option {a.selected_option}" + (
                    f" ({a.clarification})" if a.clarification else ""
                )
                for a in answers
            )
            await self._pool.send(
                self._session_id,
                f"User answered: {answer_text}. Adjust the plan accordingly.",
            )

    async def _execute_workers(
        self, task: Task, briefs: list[dict], wt_path: Path,
    ) -> list[WorkerResult]:
        # Group briefs by file overlap
        independent: list[WorkerBrief] = []
        for i, b in enumerate(briefs):
            worker_id = make_worker_id(task.id, i)
            independent.append(WorkerBrief(
                worker_id=worker_id,
                task_id=task.id,
                summary=b.get("summary", ""),
                files=tuple(b.get("files", ())),
            ))

        # Detect file conflicts
        parallel, serial = partition_by_conflict(independent)

        results: list[WorkerResult] = []

        # Run parallel workers concurrently
        if parallel:
            tasks = []
            for brief in parallel:
                worker = await self._workers.spawn(brief, wt_path)
                tasks.append(self._workers.run(worker, worktree_path=wt_path))
            results.extend(await asyncio.gather(*tasks))

        # Run serial workers sequentially
        for brief in serial:
            worker = await self._workers.spawn(brief, wt_path)
            result = await self._workers.run(worker, worktree_path=wt_path)
            results.append(result)

        return results

    async def _review(self, task: Task, results: list[WorkerResult]) -> dict:
        await self._bus.emit(EventType.REVIEW_STARTED, task_id=task.id)
        summary = "\n".join(
            f"Worker {r.worker_id} ({'succeeded' if r.success else 'failed'}): "
            f"{r.summary or r.error or 'no details'} (files: {r.files_changed})"
            for r in results
        )
        prompt = (
            f"Review these worker results for plan adherence, correctness, security:\n"
            f"{summary}\n"
            f"Return JSON: {{\"approved\": bool, \"issues\": [str]}}"
        )
        response = await self._pool.send(self._session_id, prompt)
        try:
            data = json.loads(response)
        except json.JSONDecodeError:
            data = {"approved": True, "issues": []}

        if data.get("approved", True):
            return {"issues": []}
        return {"issues": data.get("issues", ["unspecified issue"])}

    async def _rework(
        self, task: Task, original_results: list[WorkerResult],
        issues: list[str], wt_path: Path,
    ) -> list[WorkerResult]:
        # Re-engage existing workers with fix instructions
        rework_briefs = []
        for i, issue in enumerate(issues):
            worker_id = make_worker_id(task.id, len(original_results) + i)
            rework_briefs.append(WorkerBrief(
                worker_id=worker_id,
                task_id=task.id,
                summary=f"Fix: {issue}",
            ))

        results = list(original_results)
        for brief in rework_briefs:
            worker = await self._workers.spawn(brief, wt_path)
            result = await self._workers.run(worker, worktree_path=wt_path)
            results.append(result)

        return results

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
            except RuntimeError:
                raise RuntimeError(
                    f"merge verification failed; worktree preserved at {wt_path}"
                )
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
            "UPDATE tasks SET status = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (status.value, task_id),
        )
