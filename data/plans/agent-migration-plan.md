# Agent Migration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Kill the legacy planner path, consolidate onto the adapter workflow, rename Planner→Agent and TaskSupervisor→Orchestrator, and wire SessionAdapter.implement() to WorkerPool.

**Architecture:** The Agent (was Planner) walks scope phases individually, calling adapter methods one by one with full event visibility. Adapters are pure phase executors — explore, design, plan, implement, review, rework — with no orchestration logic. The Orchestrator (was TaskSupervisor) claims tasks and spawns Agents unchanged.

**Tech Stack:** Python 3.11+, asyncio, aiosqlite, pytest, claude-agent-sdk, anthropic

**Spec:** `data/plans/agent-migration.md`

## Global Constraints

- All existing tests must pass after each task (some will be deleted, none should break)
- Frozen dataclasses with `__slots__` for new models
- TDD: failing test before implementation
- No network or LLM calls in tests
- `partition_by_conflict()` moves to `core/utils.py`, not duplicated

## File Structure

| File | Responsibility |
|---|---|
| `roles/agent.py` (renamed from `roles/planner.py`) | Agent class — scope walk, status transitions, events, integration |
| `tasks/orchestrator.py` (renamed from `tasks/supervisor.py`) | Orchestrator — claim tasks, spawn agents |
| `adapters/base.py` | ModelAdapter ABC — phase methods + rework(), no run() |
| `adapters/session.py` | SessionAdapter — implement() via WorkerPool, rework() via new workers |
| `adapters/agent.py` | AgentAdapter — rework() via same SDK session |
| `adapters/api.py` | APIAdapter — rework() raises NotImplementedError |
| `core/utils.py` (new) | `partition_by_conflict()` utility |
| `app.py` | Updated imports + factory wiring |

---

### Task 1: Extract `partition_by_conflict()` to shared utility

**Files:**
- Create: `src/master/core/utils.py`
- Create: `tests/test_utils.py`
- Modify: `src/master/roles/planner.py` (import from new location)

**Interfaces:**
- Produces: `partition_by_conflict(briefs: list[WorkerBrief]) -> tuple[list[WorkerBrief], list[WorkerBrief]]`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_utils.py
from __future__ import annotations
import pytest
from master.core.entities import WorkerBrief


def _brief(wid: str, files: tuple[str, ...] = ()) -> WorkerBrief:
    return WorkerBrief(worker_id=wid, task_id="t1", summary=wid, files=files)


def test_no_overlap_all_parallel():
    from master.core.utils import partition_by_conflict
    briefs = [_brief("w0", ("a.py",)), _brief("w1", ("b.py",))]
    par, ser = partition_by_conflict(briefs)
    assert len(par) == 2
    assert len(ser) == 0


def test_overlap_goes_serial():
    from master.core.utils import partition_by_conflict
    briefs = [_brief("w0", ("a.py",)), _brief("w1", ("a.py",))]
    par, ser = partition_by_conflict(briefs)
    assert len(par) == 1
    assert len(ser) == 1


def test_no_files_is_parallel():
    from master.core.utils import partition_by_conflict
    briefs = [_brief("w0"), _brief("w1")]
    par, ser = partition_by_conflict(briefs)
    assert len(par) == 2
    assert len(ser) == 0


def test_empty_briefs():
    from master.core.utils import partition_by_conflict
    par, ser = partition_by_conflict([])
    assert par == []
    assert ser == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_utils.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'master.core.utils'`

- [ ] **Step 3: Create `core/utils.py` with the function**

```python
# src/master/core/utils.py
"""Shared utilities."""
from __future__ import annotations
from master.core.entities import WorkerBrief


def partition_by_conflict(
    briefs: list[WorkerBrief],
) -> tuple[list[WorkerBrief], list[WorkerBrief]]:
    """Split briefs into parallel (no file overlap) and serial (conflicts)."""
    seen: set[str] = set()
    parallel: list[WorkerBrief] = []
    serial: list[WorkerBrief] = []
    for brief in briefs:
        if brief.files and seen & set(brief.files):
            serial.append(brief)
        else:
            parallel.append(brief)
            seen.update(brief.files)
    return parallel, serial
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_utils.py -v`
Expected: PASS (4 tests)

- [ ] **Step 5: Update planner.py to import from new location**

In `src/master/roles/planner.py`, replace the `_partition_by_conflict` method usage in `_execute_workers` with an import:

```python
from master.core.utils import partition_by_conflict
```

And update the call site in `_execute_workers` from `self._partition_by_conflict(briefs)` to `partition_by_conflict(briefs)`.

- [ ] **Step 6: Run full test suite**

Run: `pytest -x -q`
Expected: All tests pass

- [ ] **Step 7: Commit**

```bash
git add src/master/core/utils.py tests/test_utils.py src/master/roles/planner.py
git commit -m "refactor: extract partition_by_conflict to core/utils"
```

---

### Task 2: Add `rework()` to ModelAdapter ABC and all adapters

**Files:**
- Modify: `src/master/adapters/base.py` (add abstract `rework()`, remove `run()`)
- Modify: `src/master/adapters/agent.py` (add `rework()`)
- Modify: `src/master/adapters/session.py` (add `rework()`)
- Modify: `src/master/adapters/api.py` (add `rework()` raising NotImplementedError)
- Modify: `src/master/roles/planner.py` (stop calling `adapter.run()`, call phases directly — temporary, will be fully rewritten in Task 4)
- Create: `tests/test_adapter_rework.py`

**Interfaces:**
- Consumes: `ModelAdapter` ABC, `ImplementResult`, `PlanResult` from `adapters/base.py`
- Produces: `rework(issues: list[str], *, cwd: Path) -> ImplementResult` on all adapters

- [ ] **Step 1: Write failing tests for rework()**

```python
# tests/test_adapter_rework.py
from __future__ import annotations
from pathlib import Path
from unittest.mock import AsyncMock, patch, MagicMock
import pytest

from master.adapters.base import ImplementResult, PlanResult


@pytest.mark.asyncio
async def test_api_adapter_rework_raises():
    from master.adapters.api import APIAdapter
    adapter = APIAdapter(model="claude-haiku-4-5", inbox=None, task_id="t1")
    with pytest.raises(NotImplementedError):
        await adapter.rework(["fix bug"], cwd=Path("/tmp"))


@pytest.mark.asyncio
async def test_session_adapter_rework_delegates_to_implement():
    from master.adapters.session import SessionAdapter
    pool = MagicMock()
    workers = MagicMock()
    adapter = SessionAdapter(pool=pool, workers=workers, inbox=None, task_id="t1", model=None)
    # Mock implement to return a result
    adapter.implement = AsyncMock(return_value=ImplementResult(
        success=True, summary="fixed", files_changed=["a.py"],
    ))
    result = await adapter.rework(["fix edge case"], cwd=Path("/tmp"))
    assert result.success
    # Verify implement was called with a PlanResult containing the issues as briefs
    call_args = adapter.implement.call_args
    plan = call_args[0][0]
    assert len(plan.briefs) == 1
    assert "fix edge case" in plan.briefs[0]["summary"]


@pytest.mark.asyncio
async def test_agent_adapter_rework_queries_sdk():
    from master.adapters.agent import AgentAdapter
    adapter = AgentAdapter(model="claude-haiku-4-5", inbox=None, task_id="t1")
    adapter._query = AsyncMock(return_value="Fixed the issues")
    adapter._git_diff_files = MagicMock(return_value=["a.py"])
    result = await adapter.rework(["missing error handling"], cwd=Path("/tmp"))
    assert result.success
    assert "a.py" in result.files_changed
    prompt = adapter._query.call_args[0][0]
    assert "missing error handling" in prompt
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_adapter_rework.py -v`
Expected: FAIL — `rework` method doesn't exist

- [ ] **Step 3: Add `rework()` to ModelAdapter ABC**

In `src/master/adapters/base.py`, add after the `review()` abstract method:

```python
@abstractmethod
async def rework(self, issues: list[str], *, cwd: Path) -> ImplementResult:
    """Re-implement to address review findings. Adapter-specific."""
    ...
```

- [ ] **Step 4: Add `rework()` to APIAdapter**

In `src/master/adapters/api.py`, add:

```python
async def rework(self, issues: list[str], *, cwd: Path) -> ImplementResult:
    raise NotImplementedError("APIAdapter cannot execute code changes")
```

- [ ] **Step 5: Add `rework()` to AgentAdapter**

In `src/master/adapters/agent.py`, add:

```python
async def rework(self, issues: list[str], *, cwd: Path) -> ImplementResult:
    prompt = "Review found these issues:\n" + "\n".join(f"- {i}" for i in issues)
    prompt += "\nFix them. Run tests. Commit."
    await self._ensure_client(cwd, permission_mode="bypassPermissions")
    text = await self._query(prompt)
    files = self._git_diff_files(cwd)
    return ImplementResult(
        success=len(files) > 0,
        summary=text[:200],
        files_changed=files,
    )
```

- [ ] **Step 6: Add `rework()` to SessionAdapter**

In `src/master/adapters/session.py`, add:

```python
async def rework(self, issues: list[str], *, cwd: Path) -> ImplementResult:
    rework_plan = PlanResult(
        summary="rework",
        briefs=[{"summary": f"Fix: {issue}", "files": []} for issue in issues],
    )
    return await self.implement(rework_plan, cwd=cwd)
```

- [ ] **Step 7: Run tests**

Run: `pytest tests/test_adapter_rework.py -v`
Expected: PASS (3 tests)

- [ ] **Step 8: Remove `run()` from ModelAdapter ABC**

In `src/master/adapters/base.py`, delete the `run()` method (lines 103-133).

- [ ] **Step 9: Update planner.py to call phases directly instead of adapter.run()**

In `src/master/roles/planner.py`, in `_run_with_adapter()`, replace the `adapter.run()` call with direct phase calls. This is a temporary bridge — Task 4 will rewrite the whole method. For now, inline the scope walk that was in `ModelAdapter.run()`:

```python
# Replace: result = await adapter.run(task.summary, scope=task.scope, cwd=wt_path)
# With:
result = None
plan_result = None
for phase in task.scope:
    if phase == "explore":
        result = await adapter.explore(task.summary, cwd=wt_path)
    elif phase == "design":
        result = await adapter.design(task.summary, cwd=wt_path)
    elif phase == "plan":
        result = await adapter.plan(task.summary, cwd=wt_path)
        plan_result = result
        if result.already_done:
            break
    elif phase == "implement":
        if plan_result is None:
            plan_result = PlanResult(summary=task.summary)
        result = await adapter.implement(plan_result, cwd=wt_path)
        if not result.success:
            break
    elif phase == "review":
        if isinstance(result, ImplementResult):
            result = await adapter.review(result, cwd=wt_path)
```

- [ ] **Step 10: Run full test suite**

Run: `pytest -x -q`
Expected: All tests pass

- [ ] **Step 11: Commit**

```bash
git add src/master/adapters/ tests/test_adapter_rework.py src/master/roles/planner.py
git commit -m "feat: add rework() to adapters, remove ModelAdapter.run()"
```

---

### Task 3: Wire SessionAdapter.implement() to WorkerPool

**Files:**
- Modify: `src/master/adapters/session.py` (replace stub with real implementation)
- Modify: `tests/test_session_adapter.py` (update implement test)

**Interfaces:**
- Consumes: `WorkerPool.spawn()`, `WorkerPool.run()`, `partition_by_conflict()` from `core/utils.py`
- Produces: `SessionAdapter.implement()` returns real `ImplementResult` with files from workers

- [ ] **Step 1: Write the failing test**

```python
# Add to tests/test_session_adapter.py or create tests/test_session_implement.py
from __future__ import annotations
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
import pytest

from master.adapters.base import PlanResult, ImplementResult
from master.adapters.session import SessionAdapter
from master.core.entities import Worker, WorkerBrief
from master.core.enums import WorkerStatus
from master.roles.worker import WorkerResult


def _make_adapter(worker_results: list[WorkerResult]) -> SessionAdapter:
    pool = MagicMock()
    pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
    pool.send = AsyncMock(return_value='{"summary": "done"}')
    pool.release = AsyncMock()

    workers = MagicMock()
    call_count = 0

    def spawn_side_effect(brief, cwd):
        return Worker(
            id=brief.worker_id, task_id=brief.task_id,
            status=WorkerStatus.STARTING, brief_summary=brief.summary,
        )
    workers.spawn = MagicMock(side_effect=spawn_side_effect)

    async def run_side_effect(worker, cwd=None):
        nonlocal call_count
        result = worker_results[call_count] if call_count < len(worker_results) else WorkerResult(
            worker_id=worker.id, success=True, summary="done",
        )
        call_count += 1
        return result
    workers.run = AsyncMock(side_effect=run_side_effect)

    return SessionAdapter(pool=pool, workers=workers, inbox=None, task_id="t1", model=None)


@pytest.mark.asyncio
async def test_implement_spawns_workers():
    results = [
        WorkerResult(worker_id="w0", success=True, summary="added divide", files_changed=["calc.py"]),
        WorkerResult(worker_id="w1", success=True, summary="added tests", files_changed=["test_calc.py"]),
    ]
    adapter = _make_adapter(results)
    plan = PlanResult(summary="add divide", briefs=[
        {"summary": "implement divide", "files": ["calc.py"]},
        {"summary": "add tests", "files": ["test_calc.py"]},
    ])
    result = await adapter.implement(plan, cwd=Path("/tmp"))
    assert result.success
    assert "calc.py" in result.files_changed
    assert "test_calc.py" in result.files_changed
    assert adapter._workers.spawn.call_count == 2


@pytest.mark.asyncio
async def test_implement_reports_failure():
    results = [
        WorkerResult(worker_id="w0", success=False, summary="failed", error="tests broke"),
    ]
    adapter = _make_adapter(results)
    plan = PlanResult(summary="fix bug", briefs=[{"summary": "fix it", "files": []}])
    result = await adapter.implement(plan, cwd=Path("/tmp"))
    assert not result.success
    assert result.error is not None


@pytest.mark.asyncio
async def test_implement_no_briefs():
    adapter = _make_adapter([])
    plan = PlanResult(summary="nothing", briefs=[])
    result = await adapter.implement(plan, cwd=Path("/tmp"))
    assert result.success
    assert result.files_changed == []


@pytest.mark.asyncio
async def test_implement_conflicting_files_run_serial():
    results = [
        WorkerResult(worker_id="w0", success=True, summary="a", files_changed=["shared.py"]),
        WorkerResult(worker_id="w1", success=True, summary="b", files_changed=["shared.py"]),
    ]
    adapter = _make_adapter(results)
    plan = PlanResult(summary="both touch shared", briefs=[
        {"summary": "part 1", "files": ["shared.py"]},
        {"summary": "part 2", "files": ["shared.py"]},
    ])
    result = await adapter.implement(plan, cwd=Path("/tmp"))
    assert result.success
    # Both workers should have been spawned (one parallel, one serial)
    assert adapter._workers.spawn.call_count == 2
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_session_implement.py -v` (or whichever file)
Expected: FAIL — stub returns empty files_changed, spawn never called

- [ ] **Step 3: Replace the stub implementation**

In `src/master/adapters/session.py`, replace `implement()`:

```python
async def implement(self, plan_result: PlanResult, *, cwd: Path) -> ImplementResult:
    if not plan_result.briefs:
        return ImplementResult(success=True, summary="no work needed", files_changed=[])

    from master.core.entities import WorkerBrief, make_worker_id
    from master.core.utils import partition_by_conflict

    briefs = [WorkerBrief(
        worker_id=make_worker_id(self._task_id, i),
        task_id=self._task_id,
        summary=b.get("summary", ""),
        files=tuple(b.get("files", ())),
    ) for i, b in enumerate(plan_result.briefs)]

    parallel, serial = partition_by_conflict(briefs)

    results = []
    if parallel:
        spawned = [self._workers.spawn(b, cwd) for b in parallel]
        results.extend(await asyncio.gather(
            *(self._workers.run(w, cwd) for w in spawned)))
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

Add `import asyncio` to the top of session.py if not already present.

- [ ] **Step 4: Check `make_worker_id` exists**

Verify `make_worker_id` exists in `core/entities.py`. If not, it's a simple function:

```python
def make_worker_id(task_id: str, index: int) -> str:
    return f"{task_id[:8]}-w{index}"
```

- [ ] **Step 5: Run tests**

Run: `pytest tests/test_session_implement.py -v`
Expected: PASS (4 tests)

- [ ] **Step 6: Run full test suite**

Run: `pytest -x -q`
Expected: All tests pass

- [ ] **Step 7: Commit**

```bash
git add src/master/adapters/session.py tests/test_session_implement.py
git commit -m "feat: wire SessionAdapter.implement() to WorkerPool"
```

---

### Task 4: Rewrite Agent.run() with inline scope walk

This is the core migration task. Replace both `_run_with_adapter()` and `_run_legacy()` with a single `run()` that walks scope phases individually.

**Files:**
- Modify: `src/master/roles/planner.py` (rewrite run(), delete legacy methods)
- Modify: `tests/test_planner.py` → will be updated in Task 6
- Create: `tests/test_agent_run.py` (new tests for the scope walk)

**Interfaces:**
- Consumes: All adapter phase methods, `WorktreeManager`, `EventBus`, `Store`
- Produces: `Agent.run(task: Task) -> TaskResult`

- [ ] **Step 1: Write failing tests for the new scope walk**

```python
# tests/test_agent_run.py
from __future__ import annotations
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from master.adapters.base import (
    ExploreResult, DesignResult, PlanResult, ImplementResult, ReviewResult,
)
from master.core.entities import Task
from master.core.enums import TaskStatus
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType


@pytest.fixture
async def store(tmp_path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def bus(store):
    return EventBus(store)


def _make_task(task_id="t1", scope=("explore", "plan", "implement", "review")):
    return Task(id=task_id, project="calc", status=TaskStatus.QUEUED,
                summary="add divide function", scope=scope)


def _mock_adapter():
    adapter = MagicMock()
    adapter.explore = AsyncMock(return_value=ExploreResult(summary="explored"))
    adapter.design = AsyncMock(return_value=DesignResult(summary="designed"))
    adapter.plan = AsyncMock(return_value=PlanResult(
        summary="plan", briefs=[{"summary": "do it", "files": ["calc.py"]}]))
    adapter.implement = AsyncMock(return_value=ImplementResult(
        success=True, summary="done", files_changed=["calc.py"]))
    adapter.review = AsyncMock(return_value=ReviewResult(approved=True))
    adapter.rework = AsyncMock(return_value=ImplementResult(
        success=True, summary="fixed", files_changed=["calc.py"]))
    adapter.shutdown = AsyncMock()
    return adapter


@pytest.mark.asyncio
async def test_happy_path_emits_events(store, bus, tmp_path):
    from master.roles.planner import Planner, ProjectConfig
    task = _make_task()
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, scope) VALUES (?, ?, ?, ?, ?)",
        (task.id, task.project, "queued", task.summary, ",".join(task.scope)),
    )
    adapter = _mock_adapter()
    project = ProjectConfig(name="calc", path=tmp_path / "calc")
    # Create a minimal repo for worktree
    repo = project.path
    repo.mkdir(parents=True)
    import subprocess
    subprocess.run(["git", "init"], cwd=repo, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, capture_output=True)
    (repo / "f.txt").write_text("x")
    subprocess.run(["git", "add", "."], cwd=repo, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, capture_output=True)

    worktrees = MagicMock()
    worktrees.create = AsyncMock(return_value=tmp_path / "wt")
    (tmp_path / "wt").mkdir()
    worktrees.rebase = AsyncMock(return_value=MagicMock(success=True))
    worktrees.fast_forward = AsyncMock(return_value=["calc.py"])
    worktrees.cleanup = AsyncMock()

    planner = Planner(
        store, bus, worktrees, MagicMock(), project,
        backend="claude",
    )

    with patch("master.roles.planner.create_adapter", return_value=adapter):
        result = await planner.run(task)

    assert result.success
    adapter.explore.assert_awaited_once()
    adapter.plan.assert_awaited_once()
    adapter.implement.assert_awaited_once()
    adapter.review.assert_awaited_once()

    events = await bus.query(types=[EventType.RESEARCH_STARTED])
    assert len(events) >= 1
    events = await bus.query(types=[EventType.TASK_COMPLETED])
    assert len(events) >= 1


@pytest.mark.asyncio
async def test_review_failure_triggers_rework(store, bus, tmp_path):
    from master.roles.planner import Planner, ProjectConfig
    task = _make_task()
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, scope) VALUES (?, ?, ?, ?, ?)",
        (task.id, task.project, "queued", task.summary, ",".join(task.scope)),
    )
    adapter = _mock_adapter()
    # First review fails, second passes
    adapter.review = AsyncMock(side_effect=[
        ReviewResult(approved=False, issues=["no tests"]),
        ReviewResult(approved=True),
    ])

    worktrees = MagicMock()
    worktrees.create = AsyncMock(return_value=tmp_path / "wt")
    (tmp_path / "wt").mkdir()
    worktrees.rebase = AsyncMock(return_value=MagicMock(success=True))
    worktrees.fast_forward = AsyncMock(return_value=["calc.py"])
    worktrees.cleanup = AsyncMock()

    project = ProjectConfig(name="calc", path=tmp_path / "calc")
    repo = project.path
    repo.mkdir(parents=True)
    import subprocess
    subprocess.run(["git", "init"], cwd=repo, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, capture_output=True)
    (repo / "f.txt").write_text("x")
    subprocess.run(["git", "add", "."], cwd=repo, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, capture_output=True)

    planner = Planner(
        store, bus, worktrees, MagicMock(), project,
        backend="claude",
    )

    with patch("master.roles.planner.create_adapter", return_value=adapter):
        result = await planner.run(task)

    assert result.success
    adapter.rework.assert_awaited_once()
    events = await bus.query(types=[EventType.REVIEW_FAILED])
    assert len(events) >= 1


@pytest.mark.asyncio
async def test_already_done_skips_execution(store, bus, tmp_path):
    from master.roles.planner import Planner, ProjectConfig
    task = _make_task()
    await store.execute(
        "INSERT INTO tasks (id, project, status, summary, scope) VALUES (?, ?, ?, ?, ?)",
        (task.id, task.project, "queued", task.summary, ",".join(task.scope)),
    )
    adapter = _mock_adapter()
    adapter.plan = AsyncMock(return_value=PlanResult(
        summary="already done", already_done=True, reason="already implemented"))

    worktrees = MagicMock()
    worktrees.create = AsyncMock(return_value=tmp_path / "wt")
    (tmp_path / "wt").mkdir()
    worktrees.cleanup = AsyncMock()

    project = ProjectConfig(name="calc", path=tmp_path / "calc")
    repo = project.path
    repo.mkdir(parents=True)
    import subprocess
    subprocess.run(["git", "init"], cwd=repo, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, capture_output=True)
    (repo / "f.txt").write_text("x")
    subprocess.run(["git", "add", "."], cwd=repo, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, capture_output=True)

    planner = Planner(
        store, bus, worktrees, MagicMock(), project,
        backend="claude",
    )

    with patch("master.roles.planner.create_adapter", return_value=adapter):
        result = await planner.run(task)

    assert result.success
    adapter.implement.assert_not_awaited()
    adapter.review.assert_not_awaited()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_agent_run.py -v`
Expected: FAIL (tests rely on new scope walk behavior)

- [ ] **Step 3: Rewrite Planner.run()**

Replace `run()`, `_run_with_adapter()`, and `_run_legacy()` in `src/master/roles/planner.py` with a single `run()` method that walks scope phases individually. See the full scope walk code in `data/plans/agent-migration.md` under "Agent.run() — the scope walk". Key points:

- For each phase in `task.scope`, call the corresponding adapter method directly
- Emit events between phases (RESEARCH_STARTED, RESEARCH_COMPLETE, PLAN_CREATED, etc.)
- Set status transitions (PLANNING → RUNNING → REVIEWING → INTEGRATING → DONE)
- Handle review-rework loop: call `adapter.review()`, if not approved call `adapter.rework()`, loop up to 3 times
- Handle `already_done` from plan phase — skip implement+review
- Handle scope expansion for explore/design-only scopes
- Call `_integrate()` after successful implementation
- Error handling: CancelledError → CANCELLED, BaseException → FAILED
- Finally: `adapter.shutdown()` + worktree cleanup on failure

- [ ] **Step 4: Delete legacy methods**

Delete these methods from the class:
- `_run_legacy`
- `_run_with_adapter` (replaced by `run`)
- `_research_and_plan`
- `_research_execute`
- `_review_findings`
- `_self_execute`
- `_gather_input`
- `_execute_workers`
- `_partition_by_conflict` (now in core/utils.py)
- `_rework`
- `_review`

Keep these methods (still needed):
- `_integrate`
- `_ask_scope_expansion`
- `_set_status`
- `_next_phase_options` (module-level function)

- [ ] **Step 5: Remove pool/workers from Planner.__init__**

The Agent no longer uses pool or workers directly. Remove `pool` and `workers` parameters from `__init__`. The adapter factory handles injecting these into adapters that need them.

Update `__init__` signature:
```python
def __init__(
    self,
    store: Store,
    bus: EventBus,
    worktrees: WorktreeManager,
    inbox: InboxManager,
    project: ProjectConfig,
    *,
    backend: str,
    model: str | None = None,
    pool=None,      # still passed through to adapter factory
    workers=None,   # still passed through to adapter factory
) -> None:
```

Keep `pool` and `workers` as pass-through for the adapter factory call, but the Agent itself never uses them.

- [ ] **Step 6: Run tests**

Run: `pytest tests/test_agent_run.py -v`
Expected: PASS (3 tests)

- [ ] **Step 7: Run full test suite**

Run: `pytest -x -q`
Expected: Some existing tests may need updating — fix any import or signature mismatches. The key is that the new scope walk tests pass and no unrelated tests break.

- [ ] **Step 8: Commit**

```bash
git add src/master/roles/planner.py tests/test_agent_run.py
git commit -m "feat: rewrite Agent.run() with inline scope walk, delete legacy path"
```

---

### Task 5: Rename Planner → Agent, TaskSupervisor → Orchestrator

Pure rename task. No logic changes.

**Files:**
- Rename: `src/master/roles/planner.py` → `src/master/roles/agent.py`
- Rename: `src/master/tasks/supervisor.py` → `src/master/tasks/orchestrator.py`
- Modify: `src/master/app.py` (update imports)
- Modify: all test files that import from these modules

**Interfaces:**
- Produces: `Agent` class at `master.roles.agent`, `Orchestrator` at `master.tasks.orchestrator`

- [ ] **Step 1: Rename planner.py → agent.py**

```bash
git mv src/master/roles/planner.py src/master/roles/agent.py
```

- [ ] **Step 2: Rename class and symbols in agent.py**

In `src/master/roles/agent.py`:
- `class Planner` → `class Agent`
- `ProjectConfig` stays (it's a data class, name is fine)
- `TaskResult` stays
- Update docstrings mentioning "planner"

- [ ] **Step 3: Rename supervisor.py → orchestrator.py**

```bash
git mv src/master/tasks/supervisor.py src/master/tasks/orchestrator.py
```

- [ ] **Step 4: Rename class and symbols in orchestrator.py**

In `src/master/tasks/orchestrator.py`:
- `class TaskSupervisor` → `class Orchestrator`
- `class PlannerLike` → `class AgentLike`
- `PlannerFactory` → `AgentFactory`
- `self._planner_factory` → `self._agent_factory`
- `planner = self._planner_factory(...)` → `agent = self._agent_factory(...)`
- `self._active` dict: task name `f"planner:{task.id}"` → `f"agent:{task.id}"`
- Update docstrings

- [ ] **Step 5: Update app.py imports**

In `src/master/app.py`:
```python
# Before:
from master.roles.planner import Planner
from master.roles.planner import ProjectConfig as PlannerProjectConfig
from master.tasks.supervisor import TaskSupervisor

# After:
from master.roles.agent import Agent
from master.roles.agent import ProjectConfig as AgentProjectConfig
from master.tasks.orchestrator import Orchestrator
```

Update all references in app.py: `Planner(` → `Agent(`, `TaskSupervisor(` → `Orchestrator(`, `PlannerProjectConfig` → `AgentProjectConfig`.

- [ ] **Step 6: Update test imports**

Files to update (find/replace):

| File | Change |
|---|---|
| `tests/test_planner.py` | `from master.roles.planner` → `from master.roles.agent` |
| `tests/test_planner_adapter.py` | Same |
| `tests/test_scope_expansion.py` | Same, also `_next_phase_options` import |
| `tests/test_opencode_integration.py` | Same |
| `tests/test_supervisor.py` | `from master.tasks.supervisor import TaskSupervisor` → `from master.tasks.orchestrator import Orchestrator` |
| `tests/test_app_new.py` | `from master.tasks.supervisor` → `from master.tasks.orchestrator` |
| `tests/test_agent_run.py` | `from master.roles.planner` → `from master.roles.agent` |
| `tests/e2e/test_core_flows.py` | Same |
| `tests/e2e/test_multitask.py` | Same |
| `tests/e2e/test_escalation.py` | Same |

Also rename class references in test assertions and mocks.

- [ ] **Step 7: Run full test suite**

Run: `pytest -x -q`
Expected: All tests pass

- [ ] **Step 8: Commit**

```bash
git add -A
git commit -m "refactor: rename Planner → Agent, TaskSupervisor → Orchestrator"
```

---

### Task 6: Clean up tests

Delete useless tests, rename test files, verify the suite is clean.

**Files:**
- Rename: `tests/test_planner.py` → `tests/test_agent.py`
- Rename: `tests/test_planner_adapter.py` → `tests/test_agent_adapter_integration.py` (or delete if redundant with test_agent_run.py)
- Rename: `tests/test_supervisor.py` → `tests/test_orchestrator.py`
- Delete: tests identified as useless in the earlier analysis (optional — can be a separate task)

- [ ] **Step 1: Rename test files**

```bash
git mv tests/test_planner.py tests/test_agent.py
git mv tests/test_supervisor.py tests/test_orchestrator.py
```

- [ ] **Step 2: Update class/function references in renamed files**

In `tests/test_agent.py`: Update all `Planner` references to `Agent`, update imports.
In `tests/test_orchestrator.py`: Update `TaskSupervisor` to `Orchestrator`.

- [ ] **Step 3: Delete tests that test deleted code paths**

Tests that reference `_run_legacy`, `_gather_input`, `_execute_workers`, `_self_execute`, or other deleted methods should be removed. The new `test_agent_run.py` tests cover the replacement behavior.

Review each test in `tests/test_agent.py` — keep tests that still exercise valid behavior (worktree creation, status transitions, integration, cancellation). Delete tests that mock the pool directly (legacy path).

- [ ] **Step 4: Review test_planner_adapter.py**

If `test_planner_adapter.py` is fully redundant with `test_agent_run.py`, delete it. If it has unique coverage (e.g. adapter factory wiring), keep and rename.

- [ ] **Step 5: Run full test suite**

Run: `pytest -x -q`
Expected: All tests pass, no warnings about missing imports

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "refactor: rename and clean up test files post-migration"
```
