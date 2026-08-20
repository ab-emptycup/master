# Model Adapters & Unified Task Flow

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the planner's direct pool calls with ModelAdapters that abstract how each backend (ACP, Claude SDK, Anthropic API) plans, executes, and reviews. Merge brainstorming into the normal task queue as `kind=brainstorm`. Thin the pool to a warmup cache.

**Architecture:** A `ModelAdapter` ABC defines three phases: `plan()`, `execute()`, `review()`. Each backend implements these differently — ACP decomposes into workers, the Claude SDK runs one autonomous agent, the Anthropic API makes a single API call. The planner orchestrates phases and lifecycle (worktree, integration, inbox) without knowing the backend. Brainstorm becomes a task kind whose `plan()` output is the deliverable.

**Tech Stack:** Python 3.11+, claude-agent-sdk, anthropic, aiosqlite, pytest

**Spec:** This document (brainstormed in conversation — no separate spec file)

## Global Constraints

- All tests must pass after each task
- No network or LLM calls in tests — mock at the adapter boundary
- Frozen dataclasses with `__slots__` for models
- TDD: failing test before implementation
- Existing ACP flow must keep working throughout the refactor

---

### Task 1: Add `brainstorm` to TaskKind and update routing

Brainstorm becomes a normal task kind routed through the standard queue. The router already emits `action=brainstorm` — we just need to map it to a task instead of a separate BrainstormSession.

**Files:**
- Modify: `src/master/core/enums.py` — add `BRAINSTORM = "brainstorm"` to `TaskKind`
- Modify: `src/master/app.py` — handle `RouteAction.BRAINSTORM` by creating a Task with `kind=brainstorm`
- Modify: `src/master/roles/master.py` — keep brainstorm routing action, no changes needed
- Test: `tests/test_brainstorm_as_task.py`

**Interfaces:**
- Produces: `TaskKind.BRAINSTORM` enum value used by planner to decide flow depth

- [ ] **Step 1: Write failing test — brainstorm routed as task**

```python
# tests/test_brainstorm_as_task.py
from master.core.enums import TaskKind

def test_brainstorm_is_valid_task_kind():
    assert TaskKind.BRAINSTORM == "brainstorm"
```

- [ ] **Step 2: Run test, verify it fails**

Run: `pytest tests/test_brainstorm_as_task.py -v`
Expected: FAIL — `TaskKind` has no `BRAINSTORM` member

- [ ] **Step 3: Add BRAINSTORM to TaskKind**

In `src/master/core/enums.py`, add to the `TaskKind` enum:
```python
class TaskKind(StrEnum):
    FEATURE = "feature"
    BUG = "bug"
    RESEARCH = "research"  # was INVESTIGATION
    CHORE = "chore"
    BRAINSTORM = "brainstorm"
```

- [ ] **Step 4: Run test, verify it passes**

Run: `pytest tests/test_brainstorm_as_task.py -v`
Expected: PASS

- [ ] **Step 5: Write failing test — app creates task for brainstorm route**

```python
# tests/test_brainstorm_as_task.py (append)
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from master.core.enums import RouteAction, TaskKind

@pytest.mark.asyncio
async def test_brainstorm_route_creates_task(tmp_path):
    """When router returns action=brainstorm, app creates a task with kind=brainstorm."""
    from master.app import MasterApp
    from master.config import MasterConfig
    # ... setup MasterApp with mocks, call _handle_input with a brainstorm route
    # Assert: task inserted into DB with kind='brainstorm'
    # Assert: planner launched (not ResearcherPool)
```

Full test setup follows the pattern in `tests/test_app_new.py` — mock pool, TUI, etc.

- [ ] **Step 6: Update app.py to create task for brainstorm routes**

In `src/master/app.py`, replace the `RouteAction.BRAINSTORM` handler (lines 275-283) that calls `self._researcher_pool.start(...)` with code that creates a `Task(kind=TaskKind.BRAINSTORM)` and launches a planner — same as the `RouteAction.TASK` handler but with `kind=brainstorm`.

- [ ] **Step 7: Run full test suite**

Run: `pytest --deselect tests/test_entities.py::test_task_title_is_limited_to_40_characters`
Expected: All pass (brainstorm tests will be updated in Task 8)

- [ ] **Step 8: Commit**

```bash
git add -A
git commit -m "feat: route brainstorm as task kind, not separate system"
```

---

### Task 2: ModelAdapter ABC

Define the adapter interface. Three methods: `plan()`, `execute()`, `review()`. Each returns a typed result. The adapter receives an `on_question` callback for user interaction.

**Files:**
- Create: `src/master/adapters/__init__.py`
- Create: `src/master/adapters/base.py` — `ModelAdapter` ABC, result types
- Test: `tests/test_model_adapter_abc.py`

**Interfaces:**
- Produces: `ModelAdapter` ABC with `plan()`, `execute()`, `review()`
- Produces: `PlanResult`, `ExecutionResult`, `ReviewResult` dataclasses

- [ ] **Step 1: Write failing test — ABC cannot be instantiated**

```python
# tests/test_model_adapter_abc.py
import pytest
from master.adapters.base import ModelAdapter

def test_model_adapter_is_abstract():
    with pytest.raises(TypeError):
        ModelAdapter()
```

- [ ] **Step 2: Run test, verify import fails**

Run: `pytest tests/test_model_adapter_abc.py -v`
Expected: ModuleNotFoundError

- [ ] **Step 3: Implement ModelAdapter ABC**

```python
# src/master/adapters/base.py
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Awaitable


OnQuestion = Callable[[str, dict], Awaitable[dict]]
"""Callback: (task_id, questions_input) -> answers. Bridges to inbox."""


@dataclass(frozen=True, slots=True)
class PlanResult:
    summary: str
    briefs: list[dict] = field(default_factory=list)
    questions: list[dict] = field(default_factory=list)
    already_done: bool = False
    reason: str = ""
    raw: str = ""


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    success: bool
    summary: str
    files_changed: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass(frozen=True, slots=True)
class ReviewResult:
    approved: bool
    issues: list[str] = field(default_factory=list)


class ModelAdapter(ABC):
    """Adapts a model backend for the planner's plan/execute/review phases."""

    @abstractmethod
    async def plan(
        self,
        task_summary: str,
        task_kind: str,
        *,
        cwd: Path,
        on_question: OnQuestion | None = None,
    ) -> PlanResult:
        """Research and plan. Agent reads code, asks questions, returns plan."""

    @abstractmethod
    async def execute(
        self,
        plan: PlanResult,
        *,
        cwd: Path,
        on_question: OnQuestion | None = None,
    ) -> ExecutionResult:
        """Execute the plan. Agent edits files, runs tests, commits."""

    @abstractmethod
    async def review(
        self,
        result: ExecutionResult,
        *,
        cwd: Path,
    ) -> ReviewResult:
        """Review execution results. Check tests, lint, diff."""

    async def shutdown(self) -> None:
        """Release any resources held by this adapter."""
```

- [ ] **Step 4: Write test for concrete stub implementation**

```python
# tests/test_model_adapter_abc.py (append)
class StubAdapter(ModelAdapter):
    async def plan(self, task_summary, task_kind, *, cwd, on_question=None):
        return PlanResult(summary="plan")
    async def execute(self, plan, *, cwd, on_question=None):
        return ExecutionResult(success=True, summary="done")
    async def review(self, result, *, cwd):
        return ReviewResult(approved=True)

@pytest.mark.asyncio
async def test_stub_adapter_lifecycle():
    adapter = StubAdapter()
    plan = await adapter.plan("fix bug", "bug", cwd=Path("/tmp"))
    result = await adapter.execute(plan, cwd=Path("/tmp"))
    review = await adapter.review(result, cwd=Path("/tmp"))
    assert plan.summary == "plan"
    assert result.success
    assert review.approved
```

- [ ] **Step 5: Run tests, verify all pass**

Run: `pytest tests/test_model_adapter_abc.py -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "feat: ModelAdapter ABC with plan/execute/review phases"
```

---

### Task 3: AgentAdapter — Claude SDK with canUseTool → inbox bridge

The core adapter. Uses `ClaudeSDKClient` for multi-turn sessions. Plan mode for `plan()`, bypassPermissions for `execute()`. The `canUseTool` callback bridges `AskUserQuestion` to master's inbox.

**Files:**
- Create: `src/master/adapters/agent.py` — `AgentAdapter`
- Test: `tests/test_agent_adapter.py`

**Interfaces:**
- Consumes: `ModelAdapter` ABC from `adapters/base.py`
- Consumes: `on_question` callback matching `OnQuestion` type
- Produces: `AgentAdapter` — fully autonomous plan/execute/review

- [ ] **Step 1: Write failing test — agent adapter implements ModelAdapter**

```python
# tests/test_agent_adapter.py
from master.adapters.agent import AgentAdapter
from master.adapters.base import ModelAdapter

def test_agent_adapter_is_model_adapter():
    adapter = AgentAdapter(model="claude-sonnet-5")
    assert isinstance(adapter, ModelAdapter)
```

- [ ] **Step 2: Run test, verify import fails**

- [ ] **Step 3: Implement AgentAdapter skeleton**

```python
# src/master/adapters/agent.py
class AgentAdapter(ModelAdapter):
    def __init__(self, model: str = "claude-sonnet-5") -> None:
        self._model = model

    async def plan(self, task_summary, task_kind, *, cwd, on_question=None):
        ...  # uses ClaudeSDKClient with permission_mode="plan"

    async def execute(self, plan, *, cwd, on_question=None):
        ...  # same client, switches to bypassPermissions

    async def review(self, result, *, cwd):
        ...  # agent runs tests, checks diff
```

Key implementation details:
- One `ClaudeSDKClient` per adapter instance — maintains context across plan/execute/review
- `plan()`: `ClaudeAgentOptions(permission_mode="plan", cwd=cwd)` — read-only, asks questions
- Between plan and execute: `await client.set_permission_mode("bypassPermissions")`
- `execute()`: agent edits, tests, commits. After completion, run `git diff --name-only` for ground-truth files_changed
- `review()`: agent runs tests in the worktree, reports pass/fail
- `canUseTool` callback: intercepts `AskUserQuestion`, calls `on_question(task_id, input_data)`, returns `PermissionResultAllow` with answers
- All other tools auto-approved by permission mode

- [ ] **Step 4: Write tests for plan/execute/review with mocked SDK**

Test each phase independently:
- `test_plan_returns_plan_result` — mock SDK query, verify PlanResult fields
- `test_plan_bridges_questions_to_callback` — mock AskUserQuestion, verify on_question called
- `test_execute_returns_files_from_git_diff` — mock SDK + git, verify files_changed from diff
- `test_execute_with_no_changes_returns_empty` — agent runs but changes nothing
- `test_review_runs_tests` — mock SDK, verify ReviewResult

- [ ] **Step 5: Implement fully, run tests**

- [ ] **Step 6: Commit**

```bash
git commit -m "feat: AgentAdapter — Claude SDK with canUseTool inbox bridge"
```

---

### Task 4: SessionAdapter — ACP wrapper

Wraps the existing planner/worker decomposition flow behind the ModelAdapter interface. This preserves the current ACP behavior without changes.

**Files:**
- Create: `src/master/adapters/session.py` — `SessionAdapter`
- Test: `tests/test_session_adapter.py`

**Interfaces:**
- Consumes: `ModelAdapter` ABC, `SessionPool`, `WorkerPool`
- Produces: `SessionAdapter` — existing multi-worker flow behind adapter interface

- [ ] **Step 1: Write failing test**

- [ ] **Step 2: Implement SessionAdapter**

`plan()`: acquires pool session, sends research prompt, parses JSON plan → `PlanResult`
`execute()`: creates WorkerBriefs from plan, spawns/runs workers via WorkerPool, collects WorkerResults → `ExecutionResult`
`review()`: sends review prompt to planner session, parses JSON → `ReviewResult`

This is mostly extracting existing code from `Planner` into the adapter.

- [ ] **Step 3: Tests pass**

- [ ] **Step 4: Commit**

```bash
git commit -m "feat: SessionAdapter — ACP multi-worker flow behind ModelAdapter"
```

---

### Task 5: APIAdapter — stateless Anthropic API

For tool-less roles. Single `messages.create()` call per phase. Used by the router (which only calls plan, never execute/review).

**Files:**
- Create: `src/master/adapters/api.py` — `APIAdapter`
- Test: `tests/test_api_adapter.py`

**Interfaces:**
- Consumes: `ModelAdapter` ABC, `anthropic.AsyncAnthropic`
- Produces: `APIAdapter` — single API call per phase

- [ ] **Step 1-4: Standard TDD cycle**

`plan()`: `client.messages.create()` with task prompt, parse response
`execute()`: raises NotImplementedError (API has no tools)
`review()`: `client.messages.create()` with review prompt

- [ ] **Step 5: Commit**

```bash
git commit -m "feat: APIAdapter — stateless Anthropic API for tool-less roles"
```

---

### Task 6: Adapter factory and config wiring

Create adapters from config, wire into app.py.

**Files:**
- Create: `src/master/adapters/factory.py` — `create_adapter(backend_name, model) -> ModelAdapter`
- Modify: `src/master/app.py` — create adapter from config, pass to planner
- Test: `tests/test_adapter_factory.py`

**Interfaces:**
- Consumes: `BackendConfig`, all three adapters
- Produces: `create_adapter()` factory function

- [ ] **Step 1: Write failing test**

```python
def test_factory_creates_agent_adapter_for_claude():
    from master.adapters.factory import create_adapter
    adapter = create_adapter("claude", model="claude-sonnet-5")
    assert isinstance(adapter, AgentAdapter)
```

- [ ] **Step 2: Implement factory**

```python
def create_adapter(backend: str, *, model: str | None = None, **kwargs) -> ModelAdapter:
    if backend == "claude":
        return AgentAdapter(model=model or "claude-sonnet-5")
    if backend == "acp":
        return SessionAdapter(pool=kwargs["pool"], workers=kwargs["workers"])
    if backend == "anthropic-api":
        return APIAdapter(model=model or "claude-sonnet-5")
    raise ValueError(f"unknown backend: {backend!r}")
```

- [ ] **Step 3: Wire into app.py**

Replace planner creation to pass the adapter:
```python
adapter = create_adapter(
    config.backends.for_role("planner"),
    model=config.models.planner,
    pool=self._pool,
    workers=self._workers,
)
planner = Planner(store, bus, adapter, worktrees, inbox, project_cfg)
```

- [ ] **Step 4: Commit**

```bash
git commit -m "feat: adapter factory, wire config → adapter → planner"
```

---

### Task 7: Planner refactor — use adapters

Rewrite the planner to call `adapter.plan()`, `adapter.execute()`, `adapter.review()` instead of direct pool calls. The planner still owns worktree lifecycle, status transitions, integration, and inbox.

**Files:**
- Modify: `src/master/roles/planner.py` — replace pool calls with adapter calls
- Modify: `tests/test_planner.py` — mock adapter instead of pool
- Test: verify all existing planner tests pass with adapter mocks

**Interfaces:**
- Consumes: `ModelAdapter` (any adapter)
- Consumes: `WorktreeManager`, `InboxManager`
- Produces: Simplified `Planner.run()` flow

- [ ] **Step 1: Write failing test — planner uses adapter**

```python
async def test_planner_calls_adapter_plan(store, bus, mock_adapter, ...):
    planner = Planner(store, bus, mock_adapter, worktrees, inbox, project)
    await planner.run(task)
    mock_adapter.plan.assert_awaited_once()
```

- [ ] **Step 2: Refactor Planner.run()**

New flow:
```python
async def run(self, task):
    # 1. Create worktree (always, before any LLM call)
    wt_path = await self._worktrees.create(project.path, task.id)

    # 2. Plan
    plan = await self._adapter.plan(
        task.summary, task.kind.value,
        cwd=wt_path, on_question=self._question_bridge(task),
    )
    if plan.already_done:
        return TaskResult(success=True, summary=plan.reason)

    # 3. For brainstorm/research: plan is the deliverable
    if task.kind in (TaskKind.RESEARCH, TaskKind.BRAINSTORM):
        return TaskResult(success=True, summary=plan.summary)

    # 4. Execute
    result = await self._adapter.execute(
        plan, cwd=wt_path, on_question=self._question_bridge(task),
    )
    if not result.success:
        return TaskResult(success=False, error=result.error)

    # 5. Review
    review = await self._adapter.review(result, cwd=wt_path)
    if not review.approved:
        # rework: re-execute with issues as context
        ...

    # 6. Integrate (unchanged)
    await self._integrate(task)
    return TaskResult(success=True, files_changed=result.files_changed)
```

- [ ] **Step 3: Implement `_question_bridge` — inbox callback factory**

```python
def _question_bridge(self, task: Task) -> OnQuestion:
    async def bridge(task_id: str, questions_input: dict) -> dict:
        questions = [Question(...) for q in questions_input["questions"]]
        card = await self._inbox.create_card(task.id, questions)
        answers = await self._inbox.wait_for_answer(card.id)
        return {"questions": questions_input["questions"], "answers": mapped}
    return bridge
```

- [ ] **Step 4: Remove direct pool usage from planner**

The planner no longer calls `pool.acquire()`, `pool.send()`, `pool.release()`. The adapter owns all LLM communication.

- [ ] **Step 5: Update all planner tests**

Replace `mock_pool` with `mock_adapter` in test fixtures. Each test verifies the planner calls the right adapter method with the right arguments.

- [ ] **Step 6: Run full suite, verify all pass**

- [ ] **Step 7: Commit**

```bash
git commit -m "refactor: planner uses ModelAdapter instead of direct pool calls"
```

---

### Task 8: Thin the pool

The pool becomes a warmup cache for ACP. Remove session reuse, retry, token tracking. The SessionAdapter creates and manages sessions directly.

**Files:**
- Modify: `src/master/sessions/pool.py` — remove reuse, retry, token tracking
- Modify: `tests/test_session_pool.py` — update expectations
- Remove: session reuse logic, retry loop

**Interfaces:**
- Consumes: `AgentBackend` (ACP only in practice)
- Produces: Thinned `SessionPool` — `create()`, `shutdown()`, optional `warmup()`

- [ ] **Step 1: Remove session reuse from acquire**

`acquire()` always creates a new session. Remove the idle-session lookup query.

- [ ] **Step 2: Remove retry logic from send**

The `for attempt in range(max_retries + 1)` loop in `send()` is removed. Callers handle their own retry if needed. The adapter controls timeout via SDK options or httpx timeout.

- [ ] **Step 3: Remove token tracking from send**

The `get_output_tokens` / `get_input_tokens` delta tracking moves to the adapter. The pool just sends and returns.

- [ ] **Step 4: Update tests**

- [ ] **Step 5: Commit**

```bash
git commit -m "refactor: thin pool to warmup cache, remove reuse/retry/token tracking"
```

---

### Task 9: Retire brainstorm system

Remove the separate brainstorm infrastructure. Brainstorm is now a task kind handled by the normal planner flow.

**Files:**
- Remove: `src/master/harness/brainstorm.py` — `BrainstormRunner`, `ResearcherPool`
- Remove: `src/master/roles/researcher.py` — `build_researcher_prompt`
- Modify: `src/master/app.py` — remove `_researcher_pool`, `/brainstorm` command
- Modify: `src/master/core/enums.py` — remove `BrainstormStatus`, `VALID_BRAINSTORM_TRANSITIONS`
- Modify: `src/master/core/entities.py` — remove `BrainstormSession`, `BrainstormRound`, `ReviewCard`
- Modify: `src/master/events/types.py` — remove 12 brainstorm event types
- Modify: `src/master/ui/renderer.py` — remove brainstorm handlers and color map entries
- Modify: `src/master/app.py` — remove `_brainstorm_queue_lines()`, show brainstorm tasks in normal queue
- Modify: `src/master/db/schema.py` — keep tables (migration removes them), bump schema version
- Modify: `src/master/intelligence/experiences.py` — remove `BRAINSTORM_CHOICE` category
- Remove/update: `tests/test_brainstorm_runner.py`, `tests/test_brainstorm_db.py`, `tests/test_brainstorm_integration.py`, `tests/test_brainstorm_preferences.py`
- Update: tests in `test_app_new.py`, `test_master_role.py`, `test_events.py`, `test_stream_renderer.py`, `test_entities.py`, `test_experiences.py`, `test_inbox.py` that reference brainstorm types

**Interfaces:**
- Consumes: nothing — this is pure removal
- Produces: cleaner codebase, brainstorm tasks in normal queue

This is primarily deletion. The key risk is missing a reference. Approach: remove code, run `ruff check` and `pytest`, fix errors iteratively.

- [ ] **Step 1: Remove BrainstormRunner and ResearcherPool**
- [ ] **Step 2: Remove brainstorm entities and enums**
- [ ] **Step 3: Remove brainstorm event types and renderer handlers**
- [ ] **Step 4: Remove /brainstorm command and _brainstorm_queue_lines from app**
- [ ] **Step 5: Remove researcher.py**
- [ ] **Step 6: Remove/update brainstorm tests**
- [ ] **Step 7: Add schema migration to drop brainstorm tables**
- [ ] **Step 8: Run full suite, fix remaining references**
- [ ] **Step 9: Commit**

```bash
git commit -m "refactor: retire brainstorm system — brainstorm is now a task kind"
```

---

### Task 10: Clean up old backend layer

The old `AgentBackend` ABC, per-backend files in `sessions/`, the `RoutingBackend`, and the `factory.py` in `sessions/` are superseded by the new adapter layer. The pool (if kept for ACP warmup) still uses `AgentBackend` internally, but the rest of the codebase uses `ModelAdapter`.

**Files:**
- Assess which `sessions/` files are still needed (pool + ACP backend for SessionAdapter)
- Remove unused backends if no longer referenced (openai_agents.py, claude_agent.py, anthropic_api.py — their functionality moved to adapters)
- Remove `sessions/factory.py` and `RoutingBackend` — replaced by `adapters/factory.py`
- Update imports across codebase

This task is mostly cleanup — verify nothing references the old code, then remove it.

- [ ] **Step 1: Identify unused code with grep**
- [ ] **Step 2: Remove dead files**
- [ ] **Step 3: Run full suite**
- [ ] **Step 4: Commit**

```bash
git commit -m "chore: remove old backend layer, superseded by model adapters"
```
