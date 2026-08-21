# Agent Migration

Complete the adapter-based workflow by killing the legacy planner path,
renaming components to match their actual responsibilities, and wiring
SessionAdapter.implement() to WorkerPool.

Supersedes the incomplete parts of `model-adapters.md` (Tasks 7-8).

## Naming

| Before | After | Why |
|---|---|---|
| `Planner` | `Agent` | No longer plans — orchestrates task lifecycle via adapters |
| `TaskSupervisor` | `Orchestrator` | Claims tasks, spawns agents, manages lifecycle |
| `PlannerLike` | `AgentLike` | Protocol for anything with `run(task)` |
| `PlannerFactory` | `AgentFactory` | `Callable[[str], AgentLike]` |
| `_run_with_adapter` | `run` | Only path now |

File renames:
- `roles/planner.py` → `roles/agent.py`
- `tasks/supervisor.py` → `tasks/orchestrator.py`

## Responsibility Split

```
Orchestrator
  └─ Agent (per task)
       ├─ owns: worktree, status transitions, events, integration,
       │        scope walk, review-rework loop, scope expansion
       └─ delegates to: ModelAdapter
            ├─ AgentAdapter    (Claude SDK, self-contained agent with tools)
            ├─ SessionAdapter  (OpenCode via pool, spawns workers)
            └─ APIAdapter      (raw Anthropic API, routing/planning only)
```

### Orchestrator (was TaskSupervisor)

No logic changes, only renames. Responsibilities:
- Atomic claim of queued tasks (DB CAS)
- Spawn Agent per task as asyncio.Task
- Subscribe to TASK_QUEUED events for auto-pickup
- Mark crashed agents as FAILED
- Cancel all on shutdown

### Agent (was Planner)

Orchestrates task lifecycle. Walks scope phases individually, calling
each adapter method directly. Has full visibility into phase transitions.

Responsibilities:
- Create worktree (from target_ref or HEAD)
- Walk scope: call adapter.explore(), adapter.plan(), etc. one by one
- Status transitions + event emission between phases
- Review-rework loop (calls adapter.review() + adapter.rework())
- Scope expansion (ask user for next phase via inbox)
- Integration (rebase + fast-forward + cleanup)
- Error handling + cancellation

Does NOT:
- Send prompts to any LLM
- Parse JSON responses
- Spawn workers
- Decide how to rework (delegates to adapter.rework())

### ModelAdapter

Pure phase executor. No orchestration, no scope walking. Each adapter
implements phases differently.

Methods:
- `explore(task_summary, *, cwd) → ExploreResult`
- `design(task_summary, *, cwd) → DesignResult`
- `plan(task_summary, *, cwd) → PlanResult`
- `implement(plan_result, *, cwd) → ImplementResult`
- `review(result, *, cwd) → ReviewResult`
- `rework(issues, *, cwd) → ImplementResult` (new)
- `ask_user(questions) → list[Answer]` (inherited, bridges to inbox)
- `shutdown()`

No `run()` method. No callback. The Agent calls each method directly.

## Agent.run() — the scope walk

The Agent walks the scope tuple and calls each adapter method,
emitting events and managing status between phases:

```python
async def run(self, task: Task) -> TaskResult:
    adapter = create_adapter(self._backend, ...)
    try:
        wt_path = await self._worktrees.create(project_path, task.id)

        plan_result = None
        result = None

        for phase in task.scope:
            if phase == "explore":
                self._set_status(task.id, TaskStatus.PLANNING)
                await self._bus.emit(EventType.RESEARCH_STARTED, task_id=task.id)
                result = await adapter.explore(task.summary, cwd=wt_path)
                await self._bus.emit(EventType.RESEARCH_COMPLETE, task_id=task.id)

            elif phase == "design":
                result = await adapter.design(task.summary, cwd=wt_path)

            elif phase == "plan":
                result = await adapter.plan(task.summary, cwd=wt_path)
                plan_result = result
                if result.already_done:
                    self._set_status(task.id, TaskStatus.DONE)
                    await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id,
                                        data={"already_done": True})
                    return TaskResult(task.id, True, result.reason)
                await self._bus.emit(EventType.PLAN_CREATED, task_id=task.id,
                                     data={"briefs": len(result.briefs)})

            elif phase == "implement":
                self._set_status(task.id, TaskStatus.RUNNING)
                if plan_result is None:
                    plan_result = PlanResult(summary=task.summary)
                result = await adapter.implement(plan_result, cwd=wt_path)
                if not result.success:
                    self._set_status(task.id, TaskStatus.FAILED)
                    await self._bus.emit(EventType.TASK_FAILED, task_id=task.id,
                                        data={"error": result.error})
                    return TaskResult(task.id, False, error=result.error)

            elif phase == "review":
                # Review-rework loop
                for attempt in range(3):
                    self._set_status(task.id, TaskStatus.REVIEWING)
                    await self._bus.emit(EventType.REVIEW_STARTED, task_id=task.id)
                    review = await adapter.review(result, cwd=wt_path)
                    if review.approved:
                        await self._bus.emit(EventType.REVIEW_PASSED, task_id=task.id)
                        break
                    await self._bus.emit(EventType.REVIEW_FAILED, task_id=task.id,
                                        data={"findings": review.issues})
                    self._set_status(task.id, TaskStatus.RUNNING)
                    result = await adapter.rework(review.issues, cwd=wt_path)
                    if not result.success:
                        break

        # Scope exhaustion — ask user for next phase
        if isinstance(result, (ExploreResult, DesignResult)):
            next_phase = await self._ask_scope_expansion(task, ...)
            if next_phase and next_phase != "done":
                # Recurse with expanded scope
                ...

        # Integration
        if isinstance(result, ImplementResult) and result.files_changed:
            self._set_status(task.id, TaskStatus.INTEGRATING)
            await self._integrate(task)

        self._set_status(task.id, TaskStatus.DONE)
        await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id)
        return TaskResult(task.id, True, summary=result.summary, ...)

    except asyncio.CancelledError:
        self._set_status(task.id, TaskStatus.CANCELLED)
        raise
    except BaseException as exc:
        self._set_status(task.id, TaskStatus.FAILED)
        await self._bus.emit(EventType.TASK_FAILED, task_id=task.id,
                            data={"error": str(exc)})
        return TaskResult(task.id, False, error=str(exc))
    finally:
        await adapter.shutdown()
        # Cleanup worktree if failed
```

## adapter.rework()

Each adapter implements rework differently. Default raises so
backends that don't support implementation can't silently succeed.

### Base class

```python
class ModelAdapter(ABC):
    async def rework(self, issues: list[str], *, cwd: Path) -> ImplementResult:
        raise NotImplementedError
```

### AgentAdapter

Same SDK session with full context. Just tell it to fix the issues:

```python
async def rework(self, issues, *, cwd):
    prompt = "Review found these issues:\n" + "\n".join(f"- {i}" for i in issues)
    prompt += "\nFix them. Run tests. Commit."
    text = await self._query(prompt)
    files = self._git_diff_files(cwd)
    return ImplementResult(success=len(files) > 0, summary=text, files_changed=files)
```

### SessionAdapter

Spawns new workers for each issue:

```python
async def rework(self, issues, *, cwd):
    rework_plan = PlanResult(
        summary="rework",
        briefs=[{"summary": f"Fix: {issue}", "files": []} for issue in issues],
    )
    return await self.implement(rework_plan, cwd=cwd)
```

## SessionAdapter.implement()

Replace the stub with WorkerPool delegation:

```python
async def implement(self, plan_result, *, cwd):
    if not plan_result.briefs:
        return ImplementResult(success=True, summary="no work needed")

    briefs = [WorkerBrief(
        worker_id=make_worker_id(self._task_id, i),
        task_id=self._task_id,
        summary=b.get("summary", ""),
        files=tuple(b.get("files", ())),
    ) for i, b in enumerate(plan_result.briefs)]

    parallel, serial = partition_by_conflict(briefs)

    results = []
    if parallel:
        workers = [self._workers.spawn(b, cwd) for b in parallel]
        results.extend(await asyncio.gather(
            *(self._workers.run(w, cwd) for w in workers)))
    for brief in serial:
        w = self._workers.spawn(brief, cwd)
        results.append(await self._workers.run(w, cwd))

    all_files = [f for r in results for f in r.files_changed]
    any_failed = any(not r.success for r in results)

    return ImplementResult(
        success=not any_failed,
        summary="; ".join(r.summary for r in results),
        files_changed=all_files,
        error="worker(s) failed" if any_failed else None,
    )
```

`partition_by_conflict()` moves from Planner to a shared utility
(`core/utils.py` or `roles/utils.py`).

## What Gets Deleted

From `Planner` (becoming `Agent`):
- `_run_legacy()` — ~175 lines
- `_run_with_adapter()` — replaced by simpler `run()` with inline scope walk
- `_research_and_plan()` — ~20 lines
- `_research_execute()` — ~15 lines
- `_review_findings()` — ~10 lines
- `_self_execute()` — ~20 lines (dropped; one worker for trivial tasks)
- `_gather_input()` — ~35 lines (replaced by adapter.ask_user())
- `_execute_workers()` — ~35 lines (moved to SessionAdapter.implement())
- `_partition_by_conflict()` — ~15 lines (moved to utility)
- `_rework()` — ~20 lines (replaced by adapter.rework())
- `_review()` — ~20 lines (replaced by adapter.review())

From `ModelAdapter`:
- `run()` — ~30 lines (scope walk moves to Agent)

**~400 lines deleted** from planner.py + base.py.

## Files Changed

| File | Change |
|---|---|
| `roles/planner.py` → `roles/agent.py` | Rename class, delete legacy path, inline scope walk |
| `tasks/supervisor.py` → `tasks/orchestrator.py` | Rename class + protocol |
| `adapters/base.py` | Remove `run()`, add `rework()` abstract method |
| `adapters/session.py` | Wire `implement()` to WorkerPool, add `rework()` |
| `adapters/agent.py` | Add `rework()`, remove scope walk from any `run()` override |
| `adapters/api.py` | Add `rework()` (raises NotImplementedError) |
| `adapters/factory.py` | No change |
| `roles/worker.py` | No change |
| `app.py` | Update imports, rename planner_factory → agent_factory |
| `config.py` | No change |
| `core/utils.py` (new) | `partition_by_conflict()` |
| All test files referencing Planner/Supervisor | Update imports + names |

## Migration Order

1. Extract `partition_by_conflict()` to shared utility
2. Wire `SessionAdapter.implement()` to WorkerPool
3. Add `rework()` to ModelAdapter ABC + all adapters
4. Remove `run()` from ModelAdapter ABC
5. Rewrite `Agent.run()` with inline scope walk (replaces both `_run_with_adapter` and `_run_legacy`)
6. Delete all legacy helpers from Agent
7. Rename Planner → Agent, TaskSupervisor → Orchestrator
8. Update imports across codebase
9. Update tests
