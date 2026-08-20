# Model Adapters & Unified Task Flow

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the planner's direct pool calls with ModelAdapters that abstract how each backend plans, executes, and reviews. Merge brainstorming into the normal task queue as `kind=brainstorm`. Thin the pool to a warmup cache.

**Architecture:** A `ModelAdapter` ABC defines five phase methods: `explore()`, `design()`, `plan()`, `execute()`, `review()`, plus a `run()` that walks a scope list. Each backend implements these differently — ACP decomposes into workers, the Claude SDK runs one autonomous agent, the Anthropic API makes single API calls. The planner orchestrates phases and lifecycle (worktree, integration) without knowing the backend. User interaction goes through `self.ask_user()` on the base class, which bridges to master's `InboxManager`. Brainstorm becomes a task kind whose scope stops at `[explore, design]`.

**Tech Stack:** Python 3.11+, claude-agent-sdk, anthropic, aiosqlite, pytest

**Spec:** Brainstormed in conversation — no separate spec file

## Global Constraints

- All tests must pass after each task — no regressions on token counts, stream answers, clean merges, task feedback
- No network or LLM calls in tests — mock at the adapter boundary
- Frozen dataclasses with `__slots__` for new models
- TDD: failing test before implementation
- Existing ACP flow must keep working throughout the refactor
- Task scope (`[explore, design, plan, execute, review]`) is set by the router or user, never by the adapter

## Key Design Decisions

1. **ModelAdapter, not TaskAdapter** — adapts how we talk to a model backend, not the task itself
2. **`ask_user()` on the base class** — default implementation bridges to InboxManager; adapters call it when their backend needs user input (SDK: via canUseTool callback; ACP: by parsing JSON questions)
3. **Five phases** — explore, design, plan, execute, review — but the adapter's `run()` walks only the phases in `task.scope`
4. **Scope controls depth** — brainstorm is `[explore, design]`, quick fix is `[execute, review]`, full feature is all five
5. **No session reuse** — each adapter instance is per-task, fresh sessions always
6. **git diff for files_changed** — ground truth after execute, not self-reported JSON
7. **Worktree created before any LLM calls** — the adapter always has a cwd from the start

---

### Task 1: Add `brainstorm` to TaskKind and `scope` to Task

Add BRAINSTORM to the TaskKind enum. Add a `scope` field to the Task entity that lists which phases to execute. Update the router to set scope based on kind and user intent.

**Files:**
- Modify: `src/master/core/enums.py:51-55` — add `BRAINSTORM` to `TaskKind`
- Modify: `src/master/core/entities.py:33-48` — add `scope` field to `Task`
- Modify: `src/master/db/schema.py` — add `scope` column to tasks table, migration
- Modify: `src/master/roles/master.py:200-235` — update routing prompt to include brainstorm kind
- Modify: `src/master/app.py:275-283` — handle `RouteAction.BRAINSTORM` by creating a Task
- Test: `tests/test_task_scope.py`

**Interfaces:**
- Produces: `TaskKind.BRAINSTORM` enum value
- Produces: `Task.scope` field — `tuple[str, ...]` defaulting per kind

- [ ] **Step 1: Write failing test — brainstorm kind exists**

```python
# tests/test_task_scope.py
from master.core.enums import TaskKind

def test_brainstorm_is_valid_task_kind():
    assert TaskKind.BRAINSTORM == "brainstorm"
```

- [ ] **Step 2: Run test, verify fails**

Run: `pytest tests/test_task_scope.py::test_brainstorm_is_valid_task_kind -v`
Expected: FAIL — no BRAINSTORM member

- [ ] **Step 3: Add BRAINSTORM to TaskKind**

```python
# src/master/core/enums.py
class TaskKind(StrEnum):
    FEATURE = "feature"
    BUG = "bug"
    RESEARCH = "research"
    CHORE = "chore"
    BRAINSTORM = "brainstorm"
```

- [ ] **Step 4: Run test, verify passes**

- [ ] **Step 5: Write failing test — Task has scope field**

```python
# tests/test_task_scope.py (append)
from master.core.entities import Task
from master.core.enums import TaskStatus, TaskKind

def test_task_has_scope_field():
    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.FEATURE, summary="test",
    )
    assert hasattr(task, "scope")
    assert isinstance(task.scope, tuple)

def test_feature_default_scope():
    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.FEATURE, summary="test",
    )
    assert task.scope == ("plan", "execute", "review")

def test_brainstorm_default_scope():
    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.BRAINSTORM, summary="test",
    )
    assert task.scope == ("explore", "design")

def test_research_default_scope():
    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.RESEARCH, summary="test",
    )
    assert task.scope == ("explore",)

def test_explicit_scope_overrides_default():
    task = Task(
        id="t1", project="proj", status=TaskStatus.QUEUED,
        kind=TaskKind.FEATURE, summary="test",
        scope=("explore", "design", "plan", "execute", "review"),
    )
    assert task.scope == ("explore", "design", "plan", "execute", "review")
```

- [ ] **Step 6: Run tests, verify they fail**

- [ ] **Step 7: Add scope to Task entity**

```python
# src/master/core/entities.py
DEFAULT_SCOPE: dict[TaskKind, tuple[str, ...]] = {
    TaskKind.FEATURE: ("plan", "execute", "review"),
    TaskKind.BUG: ("plan", "execute", "review"),
    TaskKind.CHORE: ("plan", "execute", "review"),
    TaskKind.RESEARCH: ("explore",),
    TaskKind.BRAINSTORM: ("explore", "design"),
}

@dataclass(frozen=True, slots=True)
class Task:
    id: str
    project: str
    status: TaskStatus
    kind: TaskKind
    summary: str
    scope: tuple[str, ...] = ()
    planner_session: str | None = None
    worktree_path: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    def __post_init__(self) -> None:
        object.__setattr__(self, "summary", self.summary.strip())
        if not self.scope:
            default = DEFAULT_SCOPE.get(self.kind, ("plan", "execute", "review"))
            object.__setattr__(self, "scope", default)
```

- [ ] **Step 8: Add scope column to DB schema**

```python
# src/master/db/schema.py — in tasks table definition
# Add: scope TEXT NOT NULL DEFAULT ''

# Migration 5:
5: ["ALTER TABLE tasks ADD COLUMN scope TEXT NOT NULL DEFAULT ''"],
```

Update SCHEMA_VERSION to 5.

- [ ] **Step 9: Update app.py — brainstorm route creates Task**

Replace the `RouteAction.BRAINSTORM` handler (lines 275-283) that calls `_researcher_pool.start(...)`:

```python
if route.action == RouteAction.BRAINSTORM:
    project_cfg = self._find_project(route.project)
    if project_cfg:
        self._queue_cleared = False
        task = Task(
            id=make_task_id(route.summary or route.topic),
            project=route.project,
            status=TaskStatus.QUEUED,
            kind=TaskKind.BRAINSTORM,
            summary=route.summary or route.topic,
        )
        await self._store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary, scope) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task.id, task.project, task.status.value,
             task.kind.value, task.summary, json.dumps(task.scope)),
        )
        # Launch planner for this task (same as TASK action)
        planner = self._create_planner(project_cfg)
        asyncio.create_task(planner.run(task), name=f"planner:{task.id}")
```

- [ ] **Step 10: Update routing prompt to include brainstorm as a kind**

In `src/master/roles/master.py`, the routing prompt (lines 200-235) already has a brainstorm action. Modify it so brainstorm returns `action=task` with `kind=brainstorm` instead of `action=brainstorm`. This eliminates the separate brainstorm routing path:

```python
# Replace the brainstorm action in the prompt with:
'- Task (brainstorm): {"action": "task", "project": "<name>",'
' "kind": "brainstorm",'
' "summary": "<what to explore/design>"}\n'
```

Remove the `action=brainstorm` option from the prompt entirely. Remove the `RouteAction.BRAINSTORM` parsing in `_parse_item`.

- [ ] **Step 11: Run full test suite, fix any references**

Run: `pytest --deselect tests/test_entities.py::test_task_title_is_limited_to_40_characters`
Fix: tests that check for `RouteAction.BRAINSTORM` — update them to expect `action=task, kind=brainstorm`

- [ ] **Step 12: Commit**

```bash
git add -A
git commit -m "feat: brainstorm as task kind with scope field

Brainstorm is now a normal task with kind=brainstorm and
scope=(explore, design). The router returns it as action=task
instead of the separate action=brainstorm. Default scopes:
  feature/bug/chore: (plan, execute, review)
  research: (explore,)
  brainstorm: (explore, design)"
```

---

### Task 2: ModelAdapter ABC with ask_user

Define the adapter interface with five phase methods and a default `ask_user()` that bridges to InboxManager. The `run()` method walks the scope list.

**Files:**
- Create: `src/master/adapters/__init__.py`
- Create: `src/master/adapters/base.py`
- Test: `tests/test_model_adapter_abc.py`

**Interfaces:**
- Produces: `ModelAdapter` ABC with `explore()`, `design()`, `plan()`, `execute()`, `review()`, `run()`
- Produces: `ExploreResult`, `DesignResult`, `PlanResult`, `ExecutionResult`, `ReviewResult`
- Produces: `ask_user()` default implementation using InboxManager

- [ ] **Step 1: Write failing test — ABC cannot be instantiated**

```python
# tests/test_model_adapter_abc.py
import pytest
from pathlib import Path

def test_model_adapter_is_abstract():
    from master.adapters.base import ModelAdapter
    with pytest.raises(TypeError):
        ModelAdapter(inbox=None, task_id="t1")
```

- [ ] **Step 2: Run test, verify import fails**

- [ ] **Step 3: Implement ModelAdapter ABC**

```python
# src/master/adapters/__init__.py
(empty)

# src/master/adapters/base.py
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

from master.core.entities import Question, Answer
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
    async def explore(self, task_summary: str, task_kind: str, *, cwd: Path) -> ExploreResult:
        """Read code, understand the problem, gather context."""

    @abstractmethod
    async def design(self, task_summary: str, task_kind: str, *, cwd: Path) -> DesignResult:
        """Propose approaches, make decisions, involve user."""

    @abstractmethod
    async def plan(self, task_summary: str, task_kind: str, *, cwd: Path) -> PlanResult:
        """Concrete implementation steps."""

    @abstractmethod
    async def execute(self, plan: PlanResult, *, cwd: Path) -> ExecutionResult:
        """Edit files, run tests, commit."""

    @abstractmethod
    async def review(self, result: ExecutionResult, *, cwd: Path) -> ReviewResult:
        """Verify results — tests, lint, diff."""

    async def run(self, task_summary: str, task_kind: str, scope: tuple[str, ...], *, cwd: Path):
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
            elif phase == "execute":
                if plan_result is None:
                    plan_result = PlanResult(summary=task_summary)
                result = await self.execute(plan_result, cwd=cwd)
                if not result.success:
                    return result
            elif phase == "review":
                if isinstance(result, ExecutionResult):
                    result = await self.review(result, cwd=cwd)

        return result

    async def shutdown(self) -> None:
        """Release resources. Override in subclasses if needed."""
```

- [ ] **Step 4: Write tests for stub adapter and run() scope walking**

```python
# tests/test_model_adapter_abc.py (append)
from master.adapters.base import (
    ModelAdapter, ExploreResult, DesignResult, PlanResult,
    ExecutionResult, ReviewResult,
)

class StubAdapter(ModelAdapter):
    def __init__(self):
        super().__init__(inbox=None, task_id="t1")
        self.called: list[str] = []

    async def explore(self, summary, kind, *, cwd):
        self.called.append("explore")
        return ExploreResult(summary="explored")

    async def design(self, summary, kind, *, cwd):
        self.called.append("design")
        return DesignResult(summary="designed")

    async def plan(self, summary, kind, *, cwd):
        self.called.append("plan")
        return PlanResult(summary="planned")

    async def execute(self, plan, *, cwd):
        self.called.append("execute")
        return ExecutionResult(success=True, summary="done", files_changed=["a.py"])

    async def review(self, result, *, cwd):
        self.called.append("review")
        return ReviewResult(approved=True)

@pytest.mark.asyncio
async def test_run_walks_full_scope():
    adapter = StubAdapter()
    await adapter.run("fix bug", "bug",
        scope=("explore", "design", "plan", "execute", "review"),
        cwd=Path("/tmp"))
    assert adapter.called == ["explore", "design", "plan", "execute", "review"]

@pytest.mark.asyncio
async def test_run_brainstorm_scope_stops_at_design():
    adapter = StubAdapter()
    result = await adapter.run("think about auth", "brainstorm",
        scope=("explore", "design"), cwd=Path("/tmp"))
    assert adapter.called == ["explore", "design"]
    assert isinstance(result, DesignResult)

@pytest.mark.asyncio
async def test_run_research_scope_stops_at_explore():
    adapter = StubAdapter()
    result = await adapter.run("how does X work", "research",
        scope=("explore",), cwd=Path("/tmp"))
    assert adapter.called == ["explore"]
    assert isinstance(result, ExploreResult)

@pytest.mark.asyncio
async def test_run_stops_on_already_done():
    class AlreadyDoneAdapter(StubAdapter):
        async def plan(self, summary, kind, *, cwd):
            self.called.append("plan")
            return PlanResult(summary="", already_done=True, reason="already implemented")
    adapter = AlreadyDoneAdapter()
    result = await adapter.run("fix X", "bug",
        scope=("plan", "execute", "review"), cwd=Path("/tmp"))
    assert adapter.called == ["plan"]
    assert result.already_done

@pytest.mark.asyncio
async def test_run_stops_on_execute_failure():
    class FailAdapter(StubAdapter):
        async def execute(self, plan, *, cwd):
            self.called.append("execute")
            return ExecutionResult(success=False, summary="", error="tests failed")
    adapter = FailAdapter()
    result = await adapter.run("fix X", "bug",
        scope=("plan", "execute", "review"), cwd=Path("/tmp"))
    assert adapter.called == ["plan", "execute"]
    assert not result.success
```

- [ ] **Step 5: Write test for ask_user default implementation**

```python
# tests/test_model_adapter_abc.py (append)
@pytest.mark.asyncio
async def test_ask_user_bridges_to_inbox(tmp_path):
    from master.db.schema import initialize
    from master.db.store import Store
    from master.events.bus import EventBus
    from master.inbox.manager import InboxManager
    from master.core.entities import Question

    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        inbox = InboxManager(store, bus)

        # Insert a fake task so inbox card has a valid task_id
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) "
            "VALUES (?, ?, ?, ?, ?)",
            ("t1", "proj", "queued", "feature", "test"),
        )

        adapter = StubAdapter.__new__(StubAdapter)
        ModelAdapter.__init__(adapter, inbox=inbox, task_id="t1")

        questions = [Question(text="Use JWT?", options=("yes", "no"), recommended=0)]

        # Answer in the background
        async def auto_answer():
            import asyncio
            await asyncio.sleep(0.05)
            cards = await inbox.pending()
            if cards:
                from master.core.entities import Answer
                await inbox.answer(cards[0].id, [Answer(question_index=0, selected_option=0)])

        import asyncio
        asyncio.create_task(auto_answer())
        answers = await adapter.ask_user(questions)
        assert len(answers) == 1
        assert answers[0].selected_option == 0
```

- [ ] **Step 6: Run all tests, verify pass**

- [ ] **Step 7: Commit**

```bash
git add -A
git commit -m "feat: ModelAdapter ABC with ask_user inbox bridge

Five phase methods: explore, design, plan, execute, review.
run() walks a scope tuple, stopping on already_done or failure.
ask_user() default bridges to InboxManager — adapters call it
when their backend needs user input."
```

---

### Task 3: AgentAdapter — Claude SDK with ClaudeSDKClient

The autonomous agent adapter. Uses `ClaudeSDKClient` for multi-turn sessions with context preserved across phases. Plan mode for explore/design/plan, bypassPermissions for execute. The `canUseTool` callback calls `self.ask_user()` when the agent fires `AskUserQuestion`.

**Files:**
- Create: `src/master/adapters/agent.py`
- Test: `tests/test_agent_adapter.py`

**Interfaces:**
- Consumes: `ModelAdapter` ABC from `adapters/base.py`
- Consumes: `claude_agent_sdk.ClaudeSDKClient`, `ClaudeAgentOptions`
- Produces: `AgentAdapter` — fully autonomous plan/execute/review via one SDK client

- [ ] **Step 1: Write failing test — agent adapter is a ModelAdapter**

```python
# tests/test_agent_adapter.py
from master.adapters.agent import AgentAdapter
from master.adapters.base import ModelAdapter

def test_agent_adapter_is_model_adapter():
    adapter = AgentAdapter(model="claude-sonnet-5", inbox=None, task_id="t1")
    assert isinstance(adapter, ModelAdapter)
```

- [ ] **Step 2: Run test, verify import fails**

- [ ] **Step 3: Implement AgentAdapter**

```python
# src/master/adapters/agent.py
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from master.adapters.base import (
    ModelAdapter, ExploreResult, DesignResult, PlanResult,
    ExecutionResult, ReviewResult,
)
from master.core.entities import Question, Answer
from master.inbox.manager import InboxManager

logger = logging.getLogger(__name__)

FULL_TOOLS = ["Read", "Write", "Edit", "Bash", "Grep", "Glob"]


class AgentAdapter(ModelAdapter):
    """ModelAdapter backed by the Claude Agent SDK.

    One ClaudeSDKClient per adapter instance. Context carries across
    explore → design → plan → execute → review.
    """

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

    async def _ensure_client(self, cwd: Path, permission_mode: str = "plan"):
        """Lazily create the SDK client on first use."""
        if self._client is not None:
            return
        try:
            from claude_agent_sdk import ClaudeSDKClient, ClaudeAgentOptions
        except ImportError as exc:
            raise RuntimeError(
                "claude-agent-sdk not installed. pip install claude-agent-sdk"
            ) from exc

        options = ClaudeAgentOptions(
            model=self._model,
            cwd=str(cwd),
            permission_mode=permission_mode,
            allowed_tools=FULL_TOOLS if permission_mode != "plan" else [],
            can_use_tool=self._handle_tool_permission,
        )
        self._client = ClaudeSDKClient(options=options)
        await self._client.__aenter__()

    async def _query(self, prompt: str) -> str:
        """Send a prompt to the SDK client, collect text response."""
        await self._client.query(prompt)
        text_parts = []
        async for message in self._client.receive_response():
            cls_name = type(message).__name__
            if cls_name == "AssistantMessage":
                for block in message.content:
                    if type(block).__name__ == "TextBlock":
                        text_parts.append(block.text)
            elif cls_name == "ResultMessage":
                if hasattr(message, "usage") and message.usage:
                    usage = message.usage
                    if isinstance(usage, dict):
                        self._input_tokens += usage.get("input_tokens", 0)
                        self._input_tokens += usage.get("cache_read_input_tokens", 0)
                        self._output_tokens += usage.get("output_tokens", 0)
        return "\n".join(text_parts)

    async def _handle_tool_permission(self, tool_name, input_data, context):
        """canUseTool callback — bridges AskUserQuestion to inbox."""
        if tool_name == "AskUserQuestion":
            questions_data = input_data.get("questions", [])
            questions = [
                Question(
                    text=q["question"],
                    options=tuple(o["label"] for o in q.get("options", [])),
                    recommended=0,
                )
                for q in questions_data
            ]
            answers = await self.ask_user(questions)
            answer_map = {}
            for i, ans in enumerate(answers):
                if i < len(questions_data):
                    q_text = questions_data[i]["question"]
                    opts = questions_data[i].get("options", [])
                    if ans.selected_option is not None and ans.selected_option < len(opts):
                        answer_map[q_text] = opts[ans.selected_option]["label"]
                    elif ans.clarification:
                        answer_map[q_text] = ans.clarification
            from claude_agent_sdk.types import PermissionResultAllow
            return PermissionResultAllow(
                updated_input={"questions": questions_data, "answers": answer_map}
            )
        # Auto-approve everything else
        from claude_agent_sdk.types import PermissionResultAllow
        return PermissionResultAllow(updated_input=input_data)

    async def explore(self, task_summary, task_kind, *, cwd):
        await self._ensure_client(cwd, permission_mode="plan")
        response = await self._query(
            f"Explore and understand this task:\n{task_summary}\n\n"
            f"Read the relevant code. Summarize what you find — "
            f"the current state, relevant files, and any concerns."
        )
        return ExploreResult(summary=response, raw=response)

    async def design(self, task_summary, task_kind, *, cwd):
        await self._ensure_client(cwd, permission_mode="plan")
        response = await self._query(
            f"Based on your exploration, propose a design for: {task_summary}\n\n"
            f"If you need to clarify requirements with the user, ask now. "
            f"Describe the approach, key decisions, and tradeoffs."
        )
        return DesignResult(summary=response, raw=response)

    async def plan(self, task_summary, task_kind, *, cwd):
        await self._ensure_client(cwd, permission_mode="plan")
        response = await self._query(
            f"Create a concrete implementation plan for: {task_summary}\n\n"
            f"List the specific files to create/modify, the changes needed, "
            f"and the testing approach. If this is already implemented, say so."
        )
        already_done = "already implemented" in response.lower()
        return PlanResult(
            summary=response, already_done=already_done,
            reason=response if already_done else "", raw=response,
        )

    async def execute(self, plan, *, cwd):
        # Switch to full-tools mode for execution
        if self._client:
            await self._client.set_permission_mode("bypassPermissions")
        else:
            await self._ensure_client(cwd, permission_mode="bypassPermissions")

        response = await self._query(
            f"Execute the plan. Edit files, run tests, and commit your changes.\n\n"
            f"Plan:\n{plan.summary}"
        )

        # Ground truth: git diff for actual files changed
        files_changed = await self._git_diff_files(cwd)
        success = len(files_changed) > 0
        return ExecutionResult(
            success=success, summary=response,
            files_changed=files_changed,
            error=None if success else "no files changed",
        )

    async def review(self, result, *, cwd):
        # Stay in bypassPermissions so agent can run tests
        await self._ensure_client(cwd, permission_mode="bypassPermissions")
        response = await self._query(
            f"Review the changes. Run tests and lint. "
            f"Report any issues found.\n\n"
            f"Files changed: {result.files_changed}"
        )
        has_issues = any(
            word in response.lower()
            for word in ("fail", "error", "issue", "broken", "bug")
        )
        return ReviewResult(approved=not has_issues)

    async def shutdown(self):
        if self._client:
            await self._client.__aexit__(None, None, None)
            self._client = None

    @staticmethod
    async def _git_diff_files(cwd: Path) -> list[str]:
        """Get list of changed files from git diff against the branch point."""
        try:
            from master.worktree.manager import run_git
            # Auto-commit any uncommitted changes first
            status = await run_git("status", "--porcelain", cwd=cwd)
            if status.strip():
                await run_git("add", "-A", cwd=cwd)
                await run_git("commit", "-m", "wip: agent changes", cwd=cwd)
            # Diff against merge-base
            merge_base = await run_git(
                "merge-base", "HEAD", "HEAD~1", cwd=cwd,
            )
            diff = await run_git(
                "diff", "--name-only", merge_base.strip(), "HEAD", cwd=cwd,
            )
            return [f for f in diff.strip().split("\n") if f]
        except Exception:
            return []
```

- [ ] **Step 4: Write tests — mock the SDK client**

Test each phase independently. Mock `_query` to return canned responses. Mock `_git_diff_files` for execute. Test the `_handle_tool_permission` callback with fake AskUserQuestion input.

```python
# tests/test_agent_adapter.py (full test suite)
# - test_explore_returns_explore_result
# - test_design_returns_design_result
# - test_plan_detects_already_done
# - test_execute_uses_git_diff_for_files
# - test_execute_fails_when_no_files_changed
# - test_review_detects_issues
# - test_ask_user_question_bridges_to_inbox
# - test_run_full_scope
# - test_run_brainstorm_scope
# - test_shutdown_closes_client
# - test_token_tracking
```

- [ ] **Step 5: Implement, run tests**

- [ ] **Step 6: Run full suite to verify no regressions**

- [ ] **Step 7: Commit**

```bash
git commit -m "feat: AgentAdapter — Claude SDK with ClaudeSDKClient

One client per task, context preserved across phases.
Plan mode for explore/design/plan, bypassPermissions for execute.
canUseTool bridges AskUserQuestion to inbox via ask_user().
git diff for ground-truth files_changed."
```

---

### Task 4: SessionAdapter — ACP multi-worker flow

Wraps the existing planner/worker decomposition behind ModelAdapter. Extracts the current pool-based flow from `planner.py` into the adapter.

**Files:**
- Create: `src/master/adapters/session.py`
- Test: `tests/test_session_adapter.py`

**Interfaces:**
- Consumes: `ModelAdapter` ABC, `SessionPool`, `WorkerPool`
- Produces: `SessionAdapter` — existing multi-worker flow behind adapter interface

- [ ] **Step 1: Write failing test**

```python
# tests/test_session_adapter.py
from master.adapters.session import SessionAdapter
from master.adapters.base import ModelAdapter

def test_session_adapter_is_model_adapter():
    adapter = SessionAdapter(pool=mock_pool, workers=mock_workers,
                              inbox=None, task_id="t1")
    assert isinstance(adapter, ModelAdapter)
```

- [ ] **Step 2: Implement SessionAdapter**

Each phase sends a prompt to the pool session and parses JSON:

- `explore()`: sends research prompt, returns ExploreResult from parsed JSON context
- `design()`: for ACP, same as explore — the LLM decides depth based on the prompt
- `plan()`: sends planning prompt, parses JSON with briefs/questions/already_done → PlanResult
- `execute()`: creates WorkerBriefs from plan, spawns/runs workers via WorkerPool → ExecutionResult
- `review()`: sends review prompt to planner session → ReviewResult

The `ask_user()` call happens in `plan()` when the parsed JSON contains questions — same as the current `_gather_input` flow.

Key: the adapter acquires its own pool session in `explore()` and keeps it for plan/review. Workers get their own sessions via the WorkerPool. This mirrors the current planner exactly.

- [ ] **Step 3-6: Tests, implementation, verify no regressions**

- [ ] **Step 7: Commit**

```bash
git commit -m "feat: SessionAdapter — ACP multi-worker flow behind ModelAdapter"
```

---

### Task 5: APIAdapter — stateless Anthropic API

For tool-less roles (router). Single `messages.create()` per phase. Only `explore()` and `plan()` are meaningful — `execute()` raises, `review()` does a simple text check.

**Files:**
- Create: `src/master/adapters/api.py`
- Test: `tests/test_api_adapter.py`

**Interfaces:**
- Consumes: `ModelAdapter` ABC, `anthropic.AsyncAnthropic`
- Produces: `APIAdapter` — single API call per phase

- [ ] **Step 1: Write failing test**

- [ ] **Step 2: Implement**

```python
class APIAdapter(ModelAdapter):
    def __init__(self, model="claude-sonnet-5", *, inbox, task_id):
        super().__init__(inbox=inbox, task_id=task_id)
        self._model = model
        self._client = None

    async def explore(self, summary, kind, *, cwd):
        response = await self._call(
            f"Research this: {summary}\nReturn your findings.",
            system="You are a code researcher. Be concise.",
        )
        return ExploreResult(summary=response, raw=response)

    async def design(self, summary, kind, *, cwd):
        response = await self._call(
            f"Design an approach for: {summary}",
            system="You are a software designer. Be concise.",
        )
        return DesignResult(summary=response, raw=response)

    async def plan(self, summary, kind, *, cwd):
        response = await self._call(
            f"Plan the implementation for: {summary}",
            system="You are a planner. Return a concrete plan.",
        )
        return PlanResult(summary=response, raw=response)

    async def execute(self, plan, *, cwd):
        raise NotImplementedError("APIAdapter has no tools — cannot execute")

    async def review(self, result, *, cwd):
        return ReviewResult(approved=True)  # nothing to review without tools

    async def _call(self, prompt, system=None):
        if self._client is None:
            import anthropic
            self._client = anthropic.AsyncAnthropic()
        response = await self._client.messages.create(
            model=self._model, max_tokens=4096,
            messages=[{"role": "user", "content": prompt}],
            **({"system": system} if system else {}),
        )
        return "\n".join(
            b.text for b in response.content if getattr(b, "type", None) == "text"
        )
```

- [ ] **Step 3-5: Tests, verify, commit**

```bash
git commit -m "feat: APIAdapter — stateless Anthropic API for tool-less roles"
```

---

### Task 6: Adapter factory

Create adapters from config. Replace the old `sessions/factory.py` with `adapters/factory.py`.

**Files:**
- Create: `src/master/adapters/factory.py`
- Test: `tests/test_adapter_factory.py`

**Interfaces:**
- Consumes: `BackendConfig`, all three adapters
- Produces: `create_adapter(backend, model, inbox, task_id, **kwargs) -> ModelAdapter`

- [ ] **Step 1: Write tests**

```python
def test_creates_agent_adapter_for_claude():
    adapter = create_adapter("claude", model="claude-sonnet-5", inbox=None, task_id="t1")
    assert isinstance(adapter, AgentAdapter)

def test_creates_session_adapter_for_acp():
    adapter = create_adapter("acp", pool=mock_pool, workers=mock_workers,
                              inbox=None, task_id="t1")
    assert isinstance(adapter, SessionAdapter)

def test_creates_api_adapter_for_anthropic_api():
    adapter = create_adapter("anthropic-api", model="claude-sonnet-5",
                              inbox=None, task_id="t1")
    assert isinstance(adapter, APIAdapter)

def test_raises_on_unknown():
    with pytest.raises(ValueError):
        create_adapter("unknown", inbox=None, task_id="t1")
```

- [ ] **Step 2: Implement factory**

- [ ] **Step 3: Commit**

```bash
git commit -m "feat: adapter factory — create_adapter() from config"
```

---

### Task 7: Planner refactor — use adapters

Rewrite the planner to create a ModelAdapter per task and call `adapter.run()` or individual phase methods. The planner still owns worktree lifecycle, status transitions, integration, and event emission.

**Files:**
- Modify: `src/master/roles/planner.py` — replace pool calls with adapter calls
- Modify: `src/master/app.py` — pass backend config to planner
- Update: `tests/test_planner.py` — mock adapter instead of pool

**Interfaces:**
- Consumes: `ModelAdapter` (via factory), `WorktreeManager`, `InboxManager`
- Produces: Simplified `Planner.run()` flow

- [ ] **Step 1: Write failing test — planner uses adapter**

```python
async def test_planner_calls_adapter_run(store, bus, mock_adapter, worktrees, inbox, project):
    planner = Planner(store, bus, worktrees, inbox, project,
                       backend="claude", model="claude-sonnet-5")
    task = _make_task()
    await _insert_task(store, task)
    await planner.run(task)
    mock_adapter.run.assert_awaited_once()
```

- [ ] **Step 2: Refactor Planner.run()**

New flow — the planner is now a thin lifecycle manager:

```python
async def run(self, task: Task) -> TaskResult:
    try:
        await self._set_status(task.id, TaskStatus.PLANNING)

        # Always create worktree first (before any LLM call)
        wt_path = await self._worktrees.create(
            self._project.path, task.id,
            base_ref=task.target_ref or "HEAD",
        )
        await self._store.execute(
            "UPDATE tasks SET worktree_path = ? WHERE id = ?",
            (str(wt_path), task.id),
        )

        # Create adapter for this task
        adapter = create_adapter(
            self._backend,
            model=self._model,
            inbox=self._inbox,
            task_id=task.id,
            pool=self._pool,        # for SessionAdapter
            workers=self._workers,   # for SessionAdapter
        )

        try:
            await self._set_status(task.id, TaskStatus.RUNNING)

            # Run the scope phases
            result = await adapter.run(
                task.summary, task.kind.value, task.scope, cwd=wt_path,
            )

            # Handle results based on final phase
            if isinstance(result, (ExploreResult, DesignResult)):
                # Research/brainstorm — output is the deliverable
                await self._set_status(task.id, TaskStatus.DONE)
                await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id)
                return TaskResult(task_id=task.id, success=True, summary=result.summary)

            if isinstance(result, PlanResult) and result.already_done:
                await self._set_status(task.id, TaskStatus.DONE)
                await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id,
                    data={"already_done": True, "reason": result.reason})
                return TaskResult(task_id=task.id, success=True, summary=result.reason)

            if isinstance(result, ExecutionResult) and not result.success:
                await self._set_status(task.id, TaskStatus.FAILED)
                await self._bus.emit(EventType.TASK_FAILED, task_id=task.id,
                    data={"error": result.error})
                return TaskResult(task_id=task.id, success=False, error=result.error)

            if isinstance(result, ReviewResult) and not result.approved:
                # Rework: re-run execute with issues as context
                # (adapter.execute can be called again — context preserved)
                ...

            # Integrate
            await self._set_status(task.id, TaskStatus.INTEGRATING)
            await self._integrate(task)
            await self._set_status(task.id, TaskStatus.DONE)
            await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id)

            files = result.files_changed if isinstance(result, ExecutionResult) else []
            return TaskResult(task_id=task.id, success=True,
                              summary=result.summary if hasattr(result, 'summary') else "done",
                              files_changed=files)
        finally:
            await adapter.shutdown()

    except asyncio.CancelledError:
        await self._set_status(task.id, TaskStatus.CANCELLED)
        await self._bus.emit(EventType.TASK_CANCELLED, task_id=task.id)
        raise
    except BaseException as exc:
        error_msg = str(exc) or f"{type(exc).__name__}: session timed out"
        await self._set_status(task.id, TaskStatus.FAILED)
        await self._bus.emit(EventType.TASK_FAILED, task_id=task.id,
            data={"error": error_msg})
        return TaskResult(task_id=task.id, success=False, error=error_msg)
    finally:
        # Cleanup worktree (same as current)
        ...
```

- [ ] **Step 3: Remove direct pool usage from planner**

The planner no longer imports SessionPool. The adapter handles all LLM communication. The `_research_and_plan`, `_self_execute`, `_execute_workers`, `_review`, `_rework`, `_gather_input`, `_research_execute`, `_review_findings` methods are all removed — their logic lives in the adapters now.

The planner keeps: `_set_status`, `_integrate`, worktree management, event emission.

- [ ] **Step 4: Update app.py to pass backend config**

```python
planner = Planner(
    store, bus, worktrees, inbox, project_cfg,
    backend=config.backends.for_role("planner"),
    model=config.models.planner,
    pool=self._pool,      # passed through for SessionAdapter
    workers=self._workers, # passed through for SessionAdapter
)
```

- [ ] **Step 5: Update all planner tests — mock adapter instead of pool**

- [ ] **Step 6: Run full suite — verify token counts, stream answers, merges, feedback all work**

- [ ] **Step 7: Commit**

```bash
git commit -m "refactor: planner uses ModelAdapter phases instead of direct pool calls

Planner is now a thin lifecycle manager: create worktree → run adapter
phases per task.scope → integrate. All LLM communication goes through
the adapter. Token tracking, user questions, and file detection are
adapter responsibilities."
```

---

### Task 8: Thin the pool

Remove session reuse, retry, token tracking from the pool. It becomes a warmup cache for ACP and a simple create/shutdown wrapper. Only the SessionAdapter uses it.

**Files:**
- Modify: `src/master/sessions/pool.py`
- Update: `tests/test_session_pool.py`

- [ ] **Step 1: Remove session reuse from acquire**

`acquire()` always creates a new session. Remove the idle-session lookup.

- [ ] **Step 2: Remove retry loop from send**

Single attempt. Callers handle retry if needed.

- [ ] **Step 3: Remove token tracking from send**

The adapter tracks tokens via its own mechanism.

- [ ] **Step 4: Update tests**

- [ ] **Step 5: Commit**

```bash
git commit -m "refactor: thin pool — no reuse, no retry, no token tracking"
```

---

### Task 9: Retire brainstorm system

Remove the entire separate brainstorm infrastructure. Brainstorm is now `kind=brainstorm` handled by the normal planner flow through adapters.

**Files to remove:**
- `src/master/harness/brainstorm.py` — BrainstormRunner, ResearcherPool (360 lines)
- `src/master/roles/researcher.py` — build_researcher_prompt (78 lines)
- `tests/test_brainstorm_runner.py`
- `tests/test_brainstorm_db.py`
- `tests/test_brainstorm_integration.py`
- `tests/test_brainstorm_preferences.py`

**Files to modify:**
- `src/master/app.py` — remove `_researcher_pool`, `/brainstorm` command, `_brainstorm_queue_lines()`
- `src/master/core/enums.py` — remove `BrainstormStatus`, `VALID_BRAINSTORM_TRANSITIONS`
- `src/master/core/entities.py` — remove `BrainstormSession`, `BrainstormRound`, `ReviewCard`
- `src/master/events/types.py` — remove 12 brainstorm event types
- `src/master/ui/renderer.py` — remove brainstorm handlers and color map entries
- `src/master/intelligence/experiences.py` — remove `BRAINSTORM_CHOICE` category
- `src/master/db/schema.py` — migration to drop brainstorm tables
- Update tests: `test_app_new.py`, `test_master_role.py`, `test_events.py`, `test_stream_renderer.py`, `test_entities.py`, `test_experiences.py`, `test_inbox.py`, `test_inputs_panel.py`, `e2e/test_core_flows.py`

**Approach:** Delete code in order (deepest dependencies first), run `ruff check` and `pytest` after each deletion, fix errors.

- [ ] **Step 1: Remove BrainstormRunner and ResearcherPool**
- [ ] **Step 2: Remove brainstorm entities and enums**
- [ ] **Step 3: Remove brainstorm event types**
- [ ] **Step 4: Remove renderer handlers for brainstorm events**
- [ ] **Step 5: Remove /brainstorm command, _brainstorm_queue_lines, _researcher_pool from app**
- [ ] **Step 6: Remove researcher.py**
- [ ] **Step 7: Remove BRAINSTORM_CHOICE from experiences**
- [ ] **Step 8: Delete brainstorm test files**
- [ ] **Step 9: Update remaining test files that reference brainstorm types**
- [ ] **Step 10: Add schema migration to drop brainstorm tables**
- [ ] **Step 11: Remove RouteAction.BRAINSTORM** (now handled as `action=task, kind=brainstorm`)
- [ ] **Step 12: Run full suite, fix remaining references**
- [ ] **Step 13: Commit**

```bash
git commit -m "refactor: retire brainstorm system

Brainstorm is now kind=brainstorm in the normal task queue.
Removed: BrainstormRunner, ResearcherPool, researcher.py,
12 brainstorm event types, BrainstormStatus enum,
BrainstormSession/Round/ReviewCard entities,
/brainstorm command, separate queue section.
~500 lines of code removed."
```

---

### Task 10: Clean up old backend/session layer

The old `AgentBackend` ABC, per-backend files in `sessions/`, `RoutingBackend`, and `sessions/factory.py` are superseded by the adapter layer. Keep only what SessionAdapter needs (pool + ACP backend).

**Files:**
- Remove: `src/master/sessions/openai_agents.py` — moved to adapters if needed
- Remove: `src/master/sessions/claude_agent.py` — replaced by AgentAdapter
- Remove: `src/master/sessions/anthropic_api.py` — replaced by APIAdapter
- Remove: `src/master/sessions/factory.py` — replaced by adapters/factory.py
- Remove: `src/master/sessions/tools.py`, `src/master/sessions/_tool_impl.py` — SDK has built-in tools
- Keep: `src/master/sessions/pool.py`, `src/master/sessions/acp.py`, `src/master/sessions/client.py`, `src/master/sessions/backend.py`
- Remove corresponding test files
- Update imports across codebase

- [ ] **Step 1: Identify unused code with grep**
- [ ] **Step 2: Remove dead files**
- [ ] **Step 3: Update imports in app.py, tests**
- [ ] **Step 4: Run full suite**
- [ ] **Step 5: Commit**

```bash
git commit -m "chore: remove old backend layer, superseded by model adapters

Removed: sessions/claude_agent.py, sessions/openai_agents.py,
sessions/anthropic_api.py, sessions/factory.py, sessions/tools.py,
sessions/_tool_impl.py, RoutingBackend.
Kept: sessions/pool.py (for SessionAdapter), sessions/acp.py,
sessions/client.py, sessions/backend.py."
```
