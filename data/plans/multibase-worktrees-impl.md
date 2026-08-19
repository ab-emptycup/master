# Multibase Worktrees Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Route tasks to long-lived worktree branches, separate research tasks from code tasks, and add a `/merge` command for rebasing and ff-merging between branches.

**Architecture:** Add `target_ref` to the Task entity so workers branch off and merge into a specified branch instead of always using the main checkout. Research tasks (renamed from INVESTIGATION) skip the worktree/merge flow entirely. The TUI adapts to show a branch tree level when tasks target multiple branches.

**Tech Stack:** Python 3.12, asyncio, SQLite (aiosqlite), Rich (text rendering), git CLI

**Spec:** `data/plans/multibase-worktrees.md`

## Global Constraints

- All models are frozen dataclasses with `__slots__`
- `StrEnum` for all enums
- Atomic file writes for state
- `asyncio.Lock` serializes git operations in WorktreeManager
- All 293+ tests must pass after each task (`pytest`)
- Lint must pass (`ruff check .`)

## File Structure

| File | Responsibility |
|------|---------------|
| `src/master/core/enums.py` | Modify: add RESEARCH, WAITING, update transitions |
| `src/master/core/entities.py` | Modify: add target_ref to Task and RouteResult |
| `src/master/db/schema.py` | Modify: migration for target_ref column |
| `src/master/worktree/manager.py` | Modify: add resolve_worktree, discover_branches |
| `src/master/roles/master.py` | Modify: router prompt, target_ref extraction |
| `src/master/roles/planner.py` | Modify: target_ref support, research path, WAITING |
| `src/master/app.py` | Modify: colors, tree display, /merge, task wiring |

---

### Task 1: Data Model Foundations

**Files:**
- Modify: `src/master/core/enums.py:51-74`
- Modify: `src/master/core/entities.py:34-46,131-141`
- Modify: `src/master/db/schema.py:5,18-29,98-100`
- Test: `tests/test_entities.py`
- Test: `tests/test_core.py` (DB migration)

**Interfaces:**
- Produces: `TaskKind.RESEARCH` (value `"research"`), `TaskStatus.WAITING` (value `"waiting"`), updated `VALID_TASK_TRANSITIONS`, `Task.target_ref: str | None`, `RouteResult.target_ref: str | None`

- [ ] **Step 1: Write failing tests for enum changes**

Add to `tests/test_entities.py`:

```python
def test_task_kind_research():
    assert TaskKind.RESEARCH == "research"
    assert TaskKind.RESEARCH.value == "research"


def test_task_kind_no_investigation():
    assert not hasattr(TaskKind, "INVESTIGATION")
    with pytest.raises(ValueError):
        TaskKind("investigation")


def test_task_status_waiting():
    assert TaskStatus.WAITING == "waiting"


def test_waiting_transitions_from():
    assert TaskStatus.WAITING in VALID_TASK_TRANSITIONS[TaskStatus.PLANNING]
    assert TaskStatus.WAITING in VALID_TASK_TRANSITIONS[TaskStatus.RUNNING]
    assert TaskStatus.WAITING in VALID_TASK_TRANSITIONS[TaskStatus.REVIEWING]


def test_waiting_transitions_to():
    allowed = VALID_TASK_TRANSITIONS[TaskStatus.WAITING]
    assert TaskStatus.PLANNING in allowed
    assert TaskStatus.RUNNING in allowed
    assert TaskStatus.REVIEWING in allowed
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_entities.py -v -k "research or investigation or waiting"`
Expected: FAIL — `TaskKind` has no `RESEARCH`, `TaskStatus` has no `WAITING`

- [ ] **Step 3: Implement enum changes**

In `src/master/core/enums.py`:

Replace `INVESTIGATION = "investigation"` with `RESEARCH = "research"` in `TaskKind`.

Add `WAITING = "waiting"` to `TaskStatus` (between REVIEWING and INTEGRATING).

Update `VALID_TASK_TRANSITIONS`:
```python
VALID_TASK_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.QUEUED: {TaskStatus.PLANNING, TaskStatus.CANCELLED},
    TaskStatus.PLANNING: {TaskStatus.RUNNING, TaskStatus.REVIEWING, TaskStatus.WAITING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.RUNNING: {TaskStatus.REVIEWING, TaskStatus.WAITING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.REVIEWING: {TaskStatus.RUNNING, TaskStatus.INTEGRATING, TaskStatus.WAITING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.WAITING: {TaskStatus.PLANNING, TaskStatus.RUNNING, TaskStatus.REVIEWING, TaskStatus.CANCELLED},
    TaskStatus.INTEGRATING: {TaskStatus.DONE, TaskStatus.FAILED},
    TaskStatus.DONE: set(),
    TaskStatus.FAILED: {TaskStatus.QUEUED},
    TaskStatus.CANCELLED: set(),
}
```

- [ ] **Step 4: Run enum tests to verify they pass**

Run: `pytest tests/test_entities.py -v -k "research or investigation or waiting"`
Expected: PASS

- [ ] **Step 5: Write failing tests for entity changes**

Add to `tests/test_entities.py`:

```python
def test_task_target_ref():
    task = Task(
        id="t1", project="p", status=TaskStatus.QUEUED,
        kind=TaskKind.FEATURE, summary="test", target_ref="v3",
    )
    assert task.target_ref == "v3"


def test_task_target_ref_default_none():
    task = Task(
        id="t1", project="p", status=TaskStatus.QUEUED,
        kind=TaskKind.FEATURE, summary="test",
    )
    assert task.target_ref is None


def test_route_result_target_ref():
    result = RouteResult(project="master", target_ref="v3")
    assert result.target_ref == "v3"


def test_route_result_target_ref_default_none():
    result = RouteResult(project="master")
    assert result.target_ref is None
```

- [ ] **Step 6: Run tests to verify they fail**

Run: `pytest tests/test_entities.py -v -k "target_ref"`
Expected: FAIL — `Task` and `RouteResult` don't accept `target_ref`

- [ ] **Step 7: Implement entity changes**

In `src/master/core/entities.py`, add `target_ref: str | None = None` to the `Task` dataclass after `worktree_path`:

```python
@dataclass(frozen=True, slots=True)
class Task:
    id: str
    project: str
    status: TaskStatus
    kind: TaskKind
    summary: str
    planner_session: str | None = None
    worktree_path: str | None = None
    target_ref: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
```

Add `target_ref: str | None = None` to `RouteResult` after `kind`:

```python
@dataclass(frozen=True, slots=True)
class RouteResult:
    project: str
    action: RouteAction = RouteAction.TASK
    task_id: str | None = None
    kind: TaskKind = TaskKind.FEATURE
    target_ref: str | None = None
    summary: str = ""
    answer: str = ""
    question: str = ""
    feedback_message: str = ""
```

- [ ] **Step 8: Run entity tests to verify they pass**

Run: `pytest tests/test_entities.py -v -k "target_ref"`
Expected: PASS

- [ ] **Step 9: Write failing test for DB migration**

Add to `tests/test_core.py`:

```python
@pytest.mark.asyncio
async def test_schema_v3_adds_target_ref(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        await store.execute(
            "INSERT INTO tasks (id, project, summary) VALUES (?, ?, ?)",
            ("t1", "master", "test"),
        )
        row = await store.fetch_one(
            "SELECT target_ref FROM tasks WHERE id = ?", ("t1",),
        )
        assert row is not None
        assert row["target_ref"] is None


@pytest.mark.asyncio
async def test_schema_v3_migrates_investigation_to_research(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        await store.execute(
            "INSERT INTO tasks (id, project, summary, kind) VALUES (?, ?, ?, ?)",
            ("t1", "master", "test", "investigation"),
        )
        # Re-run initialize to trigger migration
        await initialize(store)
        row = await store.fetch_one(
            "SELECT kind FROM tasks WHERE id = ?", ("t1",),
        )
        assert row["kind"] == "research"
```

- [ ] **Step 10: Run DB tests to verify they fail**

Run: `pytest tests/test_core.py -v -k "schema_v3"`
Expected: FAIL — no `target_ref` column

- [ ] **Step 11: Implement DB migration**

In `src/master/db/schema.py`:

Update `SCHEMA_VERSION` to `3`.

Add `target_ref TEXT` to the `tasks` CREATE TABLE statement (after `worktree_path`):

```sql
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    kind TEXT NOT NULL DEFAULT 'feature',
    summary TEXT NOT NULL DEFAULT '',
    output_tokens INTEGER NOT NULL DEFAULT 0,
    planner_session TEXT,
    worktree_path TEXT,
    target_ref TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);
```

Add migration 3:

```python
_MIGRATIONS = {
    2: ["ALTER TABLE tasks ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0"],
    3: [
        "ALTER TABLE tasks ADD COLUMN target_ref TEXT",
        "UPDATE tasks SET kind = 'research' WHERE kind = 'investigation'",
    ],
}
```

- [ ] **Step 12: Run DB tests to verify they pass**

Run: `pytest tests/test_core.py -v -k "schema_v3"`
Expected: PASS

- [ ] **Step 13: Fix any existing tests that reference INVESTIGATION**

Run: `pytest --tb=short 2>&1 | head -80`

Search for `INVESTIGATION` or `investigation` in test files and update to `RESEARCH` / `research`.

- [ ] **Step 14: Run full test suite**

Run: `pytest`
Expected: ALL PASS

- [ ] **Step 15: Lint**

Run: `ruff check .`
Expected: PASS

- [ ] **Step 16: Commit**

```bash
git add -A
git commit -m "feat: rename INVESTIGATION→RESEARCH, add WAITING status, add target_ref to Task"
```

---

### Task 2: WorktreeManager — resolve_worktree and discover_branches

**Files:**
- Modify: `src/master/worktree/manager.py:31-51`
- Test: `tests/test_worktree_new.py`

**Interfaces:**
- Consumes: `run_git(*args, cwd)` from `worktree/manager.py`
- Produces: `WorktreeManager.resolve_worktree(project_path: Path, branch: str) -> Path | None`, `WorktreeManager.discover_branches(project_path: Path) -> list[str]`

- [ ] **Step 1: Write failing tests**

Add to `tests/test_worktree_new.py`:

```python
@pytest.mark.asyncio
async def test_resolve_worktree_finds_branch(tmp_path):
    repo = tmp_path / "main"
    repo.mkdir()
    await run_git("init", cwd=repo)
    await run_git("config", "user.email", "test@test.com", cwd=repo)
    await run_git("config", "user.name", "Test", cwd=repo)
    (repo / "file.txt").write_text("hello")
    await run_git("add", ".", cwd=repo)
    await run_git("commit", "-m", "init", cwd=repo)

    wt_path = tmp_path / "v3"
    await run_git("worktree", "add", "-b", "v3", str(wt_path), cwd=repo)

    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        wm = WorktreeManager(store, bus)

        result = await wm.resolve_worktree(repo, "v3")
        assert result == wt_path


@pytest.mark.asyncio
async def test_resolve_worktree_returns_none_for_missing(tmp_path):
    repo = tmp_path / "main"
    repo.mkdir()
    await run_git("init", cwd=repo)
    await run_git("config", "user.email", "test@test.com", cwd=repo)
    await run_git("config", "user.name", "Test", cwd=repo)
    (repo / "file.txt").write_text("hello")
    await run_git("add", ".", cwd=repo)
    await run_git("commit", "-m", "init", cwd=repo)

    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        wm = WorktreeManager(store, bus)

        result = await wm.resolve_worktree(repo, "nonexistent")
        assert result is None


@pytest.mark.asyncio
async def test_discover_branches_returns_siblings(tmp_path):
    repo = tmp_path / "projects" / "main"
    repo.mkdir(parents=True)
    await run_git("init", cwd=repo)
    await run_git("config", "user.email", "test@test.com", cwd=repo)
    await run_git("config", "user.name", "Test", cwd=repo)
    (repo / "file.txt").write_text("hello")
    await run_git("add", ".", cwd=repo)
    await run_git("commit", "-m", "init", cwd=repo)

    # Sibling worktrees
    v3_path = tmp_path / "projects" / "v3"
    rnd_path = tmp_path / "projects" / "rnd"
    await run_git("worktree", "add", "-b", "v3", str(v3_path), cwd=repo)
    await run_git("worktree", "add", "-b", "rnd", str(rnd_path), cwd=repo)

    # Non-sibling worktree
    other_path = tmp_path / "other" / "feature"
    other_path.parent.mkdir()
    await run_git("worktree", "add", "-b", "feature", str(other_path), cwd=repo)

    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        wm = WorktreeManager(store, bus)

        branches = await wm.discover_branches(repo)
        assert "v3" in branches
        assert "rnd" in branches
        # main checkout is also a sibling, so its branch appears
        assert "main" in branches or "master" in branches
        # non-sibling excluded
        assert "feature" not in branches
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_worktree_new.py -v -k "resolve_worktree or discover_branches"`
Expected: FAIL — methods don't exist

- [ ] **Step 3: Implement resolve_worktree and discover_branches**

Add to `WorktreeManager` class in `src/master/worktree/manager.py`:

```python
async def resolve_worktree(self, project_path: Path, branch: str) -> Path | None:
    output = await run_git("worktree", "list", "--porcelain", cwd=project_path)
    target = f"refs/heads/{branch}"
    current_path: Path | None = None
    for line in output.splitlines():
        if line.startswith("worktree "):
            current_path = Path(line.split(" ", 1)[1])
        elif line.startswith("branch ") and current_path is not None:
            if line.split(" ", 1)[1] == target:
                return current_path
            current_path = None
    return None

async def discover_branches(self, project_path: Path) -> list[str]:
    output = await run_git("worktree", "list", "--porcelain", cwd=project_path)
    parent = project_path.parent
    branches: list[str] = []
    current_path: Path | None = None
    for line in output.splitlines():
        if line.startswith("worktree "):
            current_path = Path(line.split(" ", 1)[1])
        elif line.startswith("branch ") and current_path is not None:
            if current_path.parent == parent:
                ref = line.split(" ", 1)[1]
                if ref.startswith("refs/heads/"):
                    branches.append(ref[len("refs/heads/"):])
            current_path = None
    return branches
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_worktree_new.py -v -k "resolve_worktree or discover_branches"`
Expected: PASS

- [ ] **Step 5: Run full test suite**

Run: `pytest`
Expected: ALL PASS

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "feat: add resolve_worktree and discover_branches to WorktreeManager"
```

---

### Task 3: Router — Kind Definitions, target_ref, Branch Context

**Files:**
- Modify: `src/master/roles/master.py:16-33,95-133,144-197`
- Test: `tests/test_master_role.py`

**Interfaces:**
- Consumes: `RouteResult.target_ref` (Task 1), `WorktreeManager.discover_branches()` (Task 2)
- Produces: `MasterRouter.__init__` accepts `worktrees: WorktreeManager | None`, LLM prompt includes kind definitions and branch context, `_parse_item` extracts `target_ref`

- [ ] **Step 1: Write failing tests**

Add to `tests/test_master_role.py`:

```python
@pytest.mark.asyncio
async def test_parse_item_extracts_target_ref(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        projects = (ProjectConfig(name="master", path=tmp_path),)
        router = MasterRouter(store, bus, pool, projects)

        data = {
            "action": "task",
            "project": "master",
            "kind": "feature",
            "summary": "add login",
            "target_ref": "v3",
        }
        result = router._parse_item(data, "add login to v3")
        assert result.target_ref == "v3"
        assert result.project == "master"


@pytest.mark.asyncio
async def test_parse_item_target_ref_defaults_none(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        projects = (ProjectConfig(name="master", path=tmp_path),)
        router = MasterRouter(store, bus, pool, projects)

        data = {
            "action": "task",
            "project": "master",
            "kind": "feature",
            "summary": "add login",
        }
        result = router._parse_item(data, "add login")
        assert result.target_ref is None


@pytest.mark.asyncio
async def test_llm_prompt_includes_kind_definitions(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(return_value='{"items": [{"action": "answer", "answer": "hi"}]}')
        pool.release = AsyncMock()
        projects = (ProjectConfig(name="master", path=tmp_path),)
        router = MasterRouter(store, bus, pool, projects)

        await router._llm_classify("do something")
        prompt = pool.send.call_args.args[1]
        assert "research" in prompt
        assert "feature" in prompt
        assert "bug" in prompt
        assert "chore" in prompt


@pytest.mark.asyncio
async def test_llm_prompt_includes_target_ref_field(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(return_value='{"items": [{"action": "answer", "answer": "hi"}]}')
        pool.release = AsyncMock()
        projects = (ProjectConfig(name="master", path=tmp_path),)
        router = MasterRouter(store, bus, pool, projects)

        await router._llm_classify("do something")
        prompt = pool.send.call_args.args[1]
        assert "target_ref" in prompt


@pytest.mark.asyncio
async def test_llm_prompt_includes_branch_context(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(return_value='{"items": [{"action": "answer", "answer": "hi"}]}')
        pool.release = AsyncMock()
        projects = (ProjectConfig(name="master", path=tmp_path),)
        worktrees = AsyncMock(spec=WorktreeManager)
        worktrees.discover_branches = AsyncMock(return_value=["main", "v3", "rnd"])
        router = MasterRouter(store, bus, pool, projects, worktrees=worktrees)

        await router._llm_classify("do something")
        prompt = pool.send.call_args.args[1]
        assert "v3" in prompt
        assert "rnd" in prompt
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_master_role.py -v -k "target_ref or kind_definitions or branch_context"`
Expected: FAIL

- [ ] **Step 3: Implement router changes**

In `src/master/roles/master.py`:

Add `worktrees` parameter to `__init__`:

```python
def __init__(
    self,
    store: Store,
    bus: EventBus,
    pool: SessionPool,
    projects: tuple[ProjectConfig, ...],
    batch_window: float = 1.0,
    model: str | None = None,
    worktrees: WorktreeManager | None = None,
) -> None:
    # ... existing fields ...
    self._worktrees = worktrees
```

Add import at top: `from master.worktree.manager import WorktreeManager`

Update `_parse_item` to extract `target_ref` (in the TASK branch, around line 128-133):

```python
return RouteResult(
    project=canonical,
    action=RouteAction.TASK,
    kind=TaskKind(data.get("kind", "feature")),
    target_ref=data.get("target_ref"),
    summary=data.get("summary", original_text),
)
```

Update `_llm_classify` prompt to include kind definitions, target_ref, and branch context. Replace the existing context string (lines 158-183) with:

```python
# Discover branches per project
branch_info = ""
if self._worktrees:
    for p in self._projects:
        try:
            branches = await self._worktrees.discover_branches(p.path)
            if branches:
                branch_info += f"  {p.name} branches: {branches}\n"
        except Exception:
            pass

context = (
    f"Projects: {project_names}\n"
    f"{branch_info}"
    f"Active tasks: {json.dumps([dict(t) for t in tasks])}\n"
    f"Recent events: {json.dumps([dict(e) for e in events])}\n"
    f"Input: {text}\n\n"
    "Classify this input. Return JSON:\n"
    '{"items": [<item>, ...]}\n\n'
    "Each item is one of:\n"
    '- Task: {"action": "task", "project": "<name>",'
    ' "kind": "<feature|bug|research|chore>",'
    ' "target_ref": "<branch or null>",'
    ' "summary": "<concise title>"}\n'
    '- Feedback: {"action": "feedback",'
    ' "task_id": "<id of active task>",'
    ' "message": "<correction or additional context>"}\n'
    '- Direct answer: {"action": "answer",'
    ' "answer": "<your response>"}\n'
    '- Clarify: {"action": "clarify",'
    ' "question": "<what you need to know>"}\n\n'
    "Kind definitions:\n"
    "- feature: build something new\n"
    "- bug: fix broken behavior\n"
    "- research: explore, investigate, brainstorm — output is findings, not code\n"
    "- chore: maintenance, cleanup, refactoring\n\n"
    "target_ref: set to a branch name when the user wants work done on a"
    " specific branch (e.g. v3, rnd). Null for the default branch.\n\n"
    "If the input corrects, amends, or adds context to an active"
    " task, return a feedback item targeting that task's id.\n"
    "If the input contains multiple independent tasks, return one"
    " item per task. Each task gets its own summary.\n"
    "If a task's target project is unclear, return a clarify item"
    " for it. Other clear tasks can still be returned as task items.\n"
    "For status questions or conversation, return a single answer item.\n"
)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_master_role.py -v -k "target_ref or kind_definitions or branch_context"`
Expected: PASS

- [ ] **Step 5: Run full test suite**

Run: `pytest`
Expected: ALL PASS

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "feat: router extracts target_ref, includes kind definitions and branch context"
```

---

### Task 4: Planner — target_ref Support

**Files:**
- Modify: `src/master/roles/planner.py:84-92,366-409`
- Modify: `src/master/app.py:242-253`
- Test: `tests/test_planner.py`

**Interfaces:**
- Consumes: `Task.target_ref` (Task 1), `WorktreeManager.resolve_worktree()` (Task 2), `RouteResult.target_ref` (Task 1)
- Produces: Planner creates worktrees branched off `target_ref` and merges into target worktree

- [ ] **Step 1: Write failing tests**

Add to `tests/test_planner.py`:

```python
@pytest.mark.asyncio
async def test_planner_uses_target_ref_as_base(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(side_effect=[
            '{"self_execute": true}',
            '{"summary": "done", "files": ["a.py"]}',
        ])
        pool.release = AsyncMock()

        mock_worktrees = AsyncMock(spec=WorktreeManager)
        mock_worktrees.create = AsyncMock(return_value=tmp_path / "wt")
        mock_worktrees.resolve_worktree = AsyncMock(return_value=tmp_path / "v3")
        mock_worktrees.rebase = AsyncMock(return_value=RebaseResult(success=True, conflicts=[]))
        mock_worktrees.fast_forward = AsyncMock(return_value=[])
        mock_worktrees.cleanup = AsyncMock()
        mock_worktrees._detect_parent_branch = AsyncMock(return_value="main")
        (tmp_path / "wt").mkdir()

        workers = WorkerManager(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = PlannerProjectConfig(name="master", path=tmp_path)

        task = Task(
            id="t1", project="master", status=TaskStatus.QUEUED,
            kind=TaskKind.FEATURE, summary="add login", target_ref="v3",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary, target_ref) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task.id, task.project, "queued", "feature", task.summary, "v3"),
        )

        planner = Planner(store, bus, pool, mock_worktrees, workers, inbox, project)
        await planner.run(task)

        mock_worktrees.create.assert_called_once_with(tmp_path, "t1", base_ref="v3")


@pytest.mark.asyncio
async def test_planner_merges_into_target_worktree(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(side_effect=[
            '{"self_execute": true}',
            '{"summary": "done", "files": ["a.py"]}',
        ])
        pool.release = AsyncMock()

        target_wt = tmp_path / "v3"
        target_wt.mkdir()
        wt = tmp_path / "wt"
        wt.mkdir()

        mock_worktrees = AsyncMock(spec=WorktreeManager)
        mock_worktrees.create = AsyncMock(return_value=wt)
        mock_worktrees.resolve_worktree = AsyncMock(return_value=target_wt)
        mock_worktrees.rebase = AsyncMock(return_value=RebaseResult(success=True, conflicts=[]))
        mock_worktrees.fast_forward = AsyncMock(return_value=[])
        mock_worktrees.cleanup = AsyncMock()

        workers = WorkerManager(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = PlannerProjectConfig(name="master", path=tmp_path)

        task = Task(
            id="t2", project="master", status=TaskStatus.QUEUED,
            kind=TaskKind.FEATURE, summary="add logout", target_ref="v3",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary, target_ref) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task.id, task.project, "queued", "feature", task.summary, "v3"),
        )

        planner = Planner(store, bus, pool, mock_worktrees, workers, inbox, project)
        await planner.run(task)

        # Rebase onto target_ref, not detected parent
        mock_worktrees.rebase.assert_called_once()
        rebase_call = mock_worktrees.rebase.call_args
        assert rebase_call.kwargs.get("onto") == "v3" or rebase_call.args[2] == "v3" if len(rebase_call.args) > 2 else rebase_call.kwargs.get("onto") == "v3"

        # FF-merge into target worktree path, not project path
        mock_worktrees.fast_forward.assert_called_once()
        ff_call = mock_worktrees.fast_forward.call_args
        assert ff_call.args[0] == target_wt
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_planner.py -v -k "target_ref"`
Expected: FAIL

- [ ] **Step 3: Implement planner target_ref support**

In `src/master/roles/planner.py`, update the `run` method's worktree creation (around line 85):

```python
# Create worktree for all code paths
base_ref = task.target_ref or "HEAD"
wt_path = await self._worktrees.create(
    self._project.path, task.id, base_ref=base_ref,
)
```

Update `_integrate` to use target_ref (replace lines 366-409):

```python
async def _integrate(self, task: Task) -> None:
    row = await self._store.fetch_one(
        "SELECT worktree_path, target_ref FROM tasks WHERE id = ?", (task.id,),
    )
    if row and row["worktree_path"]:
        wt_path = Path(row["worktree_path"])
        target_ref = row.get("target_ref")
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
```

In `src/master/app.py`, update `_handle_input` to pass target_ref when creating tasks (around line 242-253):

```python
task = Task(
    id=make_task_id(route.summary),
    project=route.project,
    status=TaskStatus.QUEUED,
    kind=TaskKind(route.kind) if isinstance(route.kind, str) else route.kind,
    summary=route.summary,
    target_ref=route.target_ref,
)
self._queue_cleared = False
await self._store.execute(
    "INSERT INTO tasks (id, project, status, kind, summary, target_ref) "
    "VALUES (?, ?, ?, ?, ?, ?)",
    (task.id, task.project, task.status.value, task.kind.value,
     task.summary, task.target_ref),
)
```

Also update MasterRouter construction in `start()` (around line 104-108) to pass worktrees:

```python
self._router = MasterRouter(
    self._store, self._bus, self._pool, self._config.projects,
    batch_window=self._config.batch_window,
    model=self._config.models.router,
    worktrees=self._worktrees,
)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_planner.py -v -k "target_ref"`
Expected: PASS

- [ ] **Step 5: Run full test suite**

Run: `pytest`
Expected: ALL PASS

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "feat: planner branches off target_ref and merges into target worktree"
```

---

### Task 5: Planner — Research Execution Path

**Files:**
- Modify: `src/master/roles/planner.py:60-162`
- Test: `tests/test_planner.py`

**Interfaces:**
- Consumes: `TaskKind.RESEARCH` (Task 1)
- Produces: Research tasks skip worktree creation and INTEGRATING, produce findings

- [ ] **Step 1: Write failing tests**

Add to `tests/test_planner.py`:

```python
@pytest.mark.asyncio
async def test_research_task_skips_worktree(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(side_effect=[
            '{"briefs": [{"summary": "research X"}]}',
            '{"findings": "X works by Y", "summary": "researched X"}',
            '{"approved": true}',
        ])
        pool.release = AsyncMock()

        mock_worktrees = AsyncMock(spec=WorktreeManager)
        workers = WorkerManager(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = PlannerProjectConfig(name="master", path=tmp_path)

        task = Task(
            id="t-research", project="master", status=TaskStatus.QUEUED,
            kind=TaskKind.RESEARCH, summary="investigate caching",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) "
            "VALUES (?, ?, ?, ?, ?)",
            (task.id, task.project, "queued", "research", task.summary),
        )

        planner = Planner(store, bus, pool, mock_worktrees, workers, inbox, project)
        result = await planner.run(task)

        mock_worktrees.create.assert_not_called()
        assert result.success


@pytest.mark.asyncio
async def test_research_task_skips_integrating(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(side_effect=[
            '{"briefs": [{"summary": "research X"}]}',
            '{"findings": "found it", "summary": "done"}',
            '{"approved": true}',
        ])
        pool.release = AsyncMock()

        mock_worktrees = AsyncMock(spec=WorktreeManager)
        workers = WorkerManager(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = PlannerProjectConfig(name="master", path=tmp_path)

        task = Task(
            id="t-research2", project="master", status=TaskStatus.QUEUED,
            kind=TaskKind.RESEARCH, summary="explore options",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) "
            "VALUES (?, ?, ?, ?, ?)",
            (task.id, task.project, "queued", "research", task.summary),
        )

        planner = Planner(store, bus, pool, mock_worktrees, workers, inbox, project)
        await planner.run(task)

        row = await store.fetch_one(
            "SELECT status FROM tasks WHERE id = ?", (task.id,),
        )
        assert row["status"] == "done"
        mock_worktrees.fast_forward.assert_not_called()
        mock_worktrees.rebase.assert_not_called()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_planner.py -v -k "research"`
Expected: FAIL

- [ ] **Step 3: Implement research execution path**

In `src/master/roles/planner.py`, add a `_research_execute` method:

```python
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
```

In the `run` method, after the `already_done` check and before worktree creation (after line 83), add the research branch:

```python
if plan.get("already_done"):
    # ... existing code ...

# Research tasks: no worktree, no merge
if task.kind == TaskKind.RESEARCH:
    await self._set_status(task.id, TaskStatus.RUNNING)
    result = await self._research_execute(task)
    await self._set_status(task.id, TaskStatus.REVIEWING)
    review = await self._review_findings(task, result)
    await self._set_status(task.id, TaskStatus.DONE)
    await self._bus.emit(EventType.TASK_COMPLETED, task_id=task.id)
    return result

# Create worktree for all code paths
# ... existing code ...
```

Add `_review_findings` method:

```python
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
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_planner.py -v -k "research"`
Expected: PASS

- [ ] **Step 5: Run full test suite**

Run: `pytest`
Expected: ALL PASS

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "feat: research tasks skip worktree/merge, produce findings"
```

---

### Task 6: Planner — WAITING Status

**Files:**
- Modify: `src/master/roles/planner.py:245-268`
- Test: `tests/test_planner.py`

**Interfaces:**
- Consumes: `TaskStatus.WAITING`, `VALID_TASK_TRANSITIONS` (Task 1)
- Produces: Planner transitions to WAITING when gathering input, restores previous status after

- [ ] **Step 1: Write failing tests**

Add to `tests/test_planner.py`:

```python
@pytest.mark.asyncio
async def test_planner_enters_waiting_on_questions(tmp_path):
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        pool.acquire = AsyncMock(return_value=MagicMock(id="s1"))
        pool.send = AsyncMock(side_effect=[
            json.dumps({
                "self_execute": False,
                "questions": [{"text": "Which approach?", "options": ["A", "B"], "recommended": 0}],
                "briefs": [{"summary": "do thing"}],
            }),
            '{"ok": true}',
            '{"summary": "done", "files": []}',
            '{"approved": true}',
        ])
        pool.release = AsyncMock()

        mock_worktrees = AsyncMock(spec=WorktreeManager)
        mock_worktrees.create = AsyncMock(return_value=tmp_path / "wt")
        mock_worktrees.rebase = AsyncMock(return_value=RebaseResult(success=True, conflicts=[]))
        mock_worktrees.fast_forward = AsyncMock(return_value=[])
        mock_worktrees.cleanup = AsyncMock()
        mock_worktrees._detect_parent_branch = AsyncMock(return_value="main")
        (tmp_path / "wt").mkdir()

        workers = WorkerManager(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = PlannerProjectConfig(name="master", path=tmp_path)

        task = Task(
            id="t-wait", project="master", status=TaskStatus.QUEUED,
            kind=TaskKind.FEATURE, summary="add feature",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) "
            "VALUES (?, ?, ?, ?, ?)",
            (task.id, task.project, "queued", "feature", task.summary),
        )

        # Pre-answer the inbox so _gather_input doesn't block
        status_log: list[str] = []
        original_set_status = planner_module_set_status = None

        planner = Planner(store, bus, pool, mock_worktrees, workers, inbox, project)
        original_set = planner._set_status

        async def tracking_set_status(task_id, status):
            status_log.append(status.value)
            await original_set(task_id, status)

        planner._set_status = tracking_set_status
        # Mock inbox to return immediately
        inbox.create_card = AsyncMock(return_value="card-1")
        inbox.wait_for_answer = AsyncMock(return_value=[])

        await planner.run(task)

        assert "waiting" in status_log
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_planner.py -v -k "waiting"`
Expected: FAIL

- [ ] **Step 3: Implement WAITING status in _gather_input**

In `src/master/roles/planner.py`, update `_gather_input` (around line 245-268):

```python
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
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_planner.py -v -k "waiting"`
Expected: PASS

- [ ] **Step 5: Run full test suite**

Run: `pytest`
Expected: ALL PASS

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "feat: planner enters WAITING status during input gathering"
```

---

### Task 7: App — Status Colors and Kind Override

**Files:**
- Modify: `src/master/app.py:47-56,485-498`
- Test: `tests/test_app_new.py`

**Interfaces:**
- Consumes: `TaskStatus.WAITING` (Task 1), `TaskKind.RESEARCH` (Task 1)
- Produces: Updated `_TASK_STATUS_STYLES`, research tasks display purple

- [ ] **Step 1: Write failing tests**

Add to `tests/test_app_new.py`:

```python
@pytest.mark.asyncio
async def test_reviewing_task_renders_orange(tmp_path, app_fixture):
    app = app_fixture
    await app._store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) "
        "VALUES (?, ?, ?, ?, ?)",
        ("t1", "master", "reviewing", "feature", "review this"),
    )
    await app._refresh_task_queue()
    rendered = app._tui.update_task_queue.call_args.args[0]
    assert "review this" in rendered.plain
    spans = [s for s in rendered._spans if s.style == "orange3"]
    assert len(spans) > 0


@pytest.mark.asyncio
async def test_waiting_task_renders_magenta(tmp_path, app_fixture):
    app = app_fixture
    await app._store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) "
        "VALUES (?, ?, ?, ?, ?)",
        ("t1", "master", "waiting", "feature", "waiting for input"),
    )
    await app._refresh_task_queue()
    rendered = app._tui.update_task_queue.call_args.args[0]
    assert "waiting for input" in rendered.plain
    spans = [s for s in rendered._spans if s.style == "magenta"]
    assert len(spans) > 0


@pytest.mark.asyncio
async def test_research_task_renders_purple(tmp_path, app_fixture):
    app = app_fixture
    await app._store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) "
        "VALUES (?, ?, ?, ?, ?)",
        ("t1", "master", "running", "research", "explore caching"),
    )
    await app._refresh_task_queue()
    rendered = app._tui.update_task_queue.call_args.args[0]
    assert "explore caching" in rendered.plain
    spans = [s for s in rendered._spans if s.style == "purple"]
    assert len(spans) > 0
```

Note: `app_fixture` should match the existing test setup pattern in `test_app_new.py`. If there's no shared fixture, create the app inline following the existing pattern (patch MasterTUI, SessionPool, OpenCodeClient, LiveServer).

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_app_new.py -v -k "orange or magenta or purple"`
Expected: FAIL

- [ ] **Step 3: Implement status colors and kind override**

In `src/master/app.py`, update `_TASK_STATUS_STYLES`:

```python
_TASK_STATUS_STYLES = {
    "queued": "dim",
    "planning": "cyan",
    "running": "yellow",
    "reviewing": "orange3",
    "waiting": "magenta",
    "integrating": "bold cyan",
    "done": "green",
    "failed": "grey50",
    "cancelled": "red",
}
```

Update the query in `_refresh_task_queue` to also SELECT `kind`:

```python
query = (
    "SELECT t.id, t.project, t.status, t.kind, t.summary, t.output_tokens, "
    "(SELECT COUNT(*) FROM workers w WHERE w.task_id = t.id "
    " AND w.status IN ('starting', 'running')) as active_workers "
    "FROM tasks t "
    + project_filter
    + ...
)
```

In the rendering loop (around line 485-498), add kind override after determining style:

```python
style = _TASK_STATUS_STYLES.get(status, "dim")
if row.get("kind") == "research":
    style = "purple"
line = Text(label, style=style, no_wrap=True)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_app_new.py -v -k "orange or magenta or purple"`
Expected: PASS

- [ ] **Step 5: Run full test suite**

Run: `pytest`
Expected: ALL PASS

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "feat: reviewing=orange, waiting=magenta, research=purple in task queue"
```

---

### Task 8: App — Adaptive Branch Tree

**Files:**
- Modify: `src/master/app.py:445-499`
- Test: `tests/test_app_new.py`

**Interfaces:**
- Consumes: `target_ref` column in tasks table (Task 1)
- Produces: Task queue shows branch level when tasks target multiple branches

- [ ] **Step 1: Write failing tests**

Add to `tests/test_app_new.py`:

```python
@pytest.mark.asyncio
async def test_tree_shows_branches_when_multiple_targets(tmp_path, app_fixture):
    app = app_fixture
    await app._store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, target_ref) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("t1", "master", "running", "feature", "add login", None),
    )
    await app._store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, target_ref) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("t2", "master", "running", "feature", "add logout", "v3"),
    )
    await app._refresh_task_queue()
    rendered = app._tui.update_task_queue.call_args.args[0]
    plain = rendered.plain
    assert "main" in plain
    assert "v3" in plain
    assert "add login" in plain
    assert "add logout" in plain


@pytest.mark.asyncio
async def test_tree_skips_branches_when_single_target(tmp_path, app_fixture):
    app = app_fixture
    await app._store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) "
        "VALUES (?, ?, ?, ?, ?)",
        ("t1", "master", "running", "feature", "add login"),
    )
    await app._store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) "
        "VALUES (?, ?, ?, ?, ?)",
        ("t2", "master", "running", "feature", "add logout"),
    )
    await app._refresh_task_queue()
    rendered = app._tui.update_task_queue.call_args.args[0]
    plain = rendered.plain
    # Branch level should not appear
    lines = [l for l in plain.split("\n") if l.strip()]
    branch_lines = [l for l in lines if l.strip() in ("main", "v3")]
    assert len(branch_lines) == 0


@pytest.mark.asyncio
async def test_tree_treats_null_target_ref_as_main(tmp_path, app_fixture):
    app = app_fixture
    await app._store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, target_ref) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("t1", "master", "running", "feature", "task a", None),
    )
    await app._store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, target_ref) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("t2", "master", "running", "feature", "task b", "v3"),
    )
    await app._refresh_task_queue()
    rendered = app._tui.update_task_queue.call_args.args[0]
    assert "main" in rendered.plain
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_app_new.py -v -k "branches or single_target or null_target"`
Expected: FAIL

- [ ] **Step 3: Implement adaptive branch tree**

In `src/master/app.py`, update `_refresh_task_queue`. Add `target_ref` to the SELECT query and refactor the rendering loop.

Update query to include target_ref:

```python
query = (
    "SELECT t.id, t.project, t.status, t.kind, t.summary, t.output_tokens, t.target_ref, "
    "..."
)
```

Replace the rendering loop (lines 477-498) with:

```python
grouped_rows: dict[str, list[Any]] = {}
for row in rows:
    grouped_rows.setdefault(row["project"], []).append(row)
lines: list[Text] = []
for project in sorted(grouped_rows):
    if lines:
        lines.append(Text())
    lines.append(Text(f"▸ {project}"))
    project_rows = grouped_rows[project]

    refs = {row.get("target_ref") or "main" for row in project_rows}
    show_branches = len(refs) > 1

    if show_branches:
        by_ref: dict[str, list] = {}
        for row in project_rows:
            ref = row.get("target_ref") or "main"
            by_ref.setdefault(ref, []).append(row)
        for ref in sorted(by_ref):
            lines.append(Text(f"    {ref}"))
            for row in by_ref[ref]:
                lines.append(self._render_task_line(row, indent="      "))
    else:
        for row in project_rows:
            lines.append(self._render_task_line(row, indent="  "))
self._tui.update_task_queue(Text("\n").join(lines))
```

Extract task line rendering into a helper:

```python
def _render_task_line(self, row: Any, indent: str = "  ") -> Text:
    status = row["status"]
    tokens = _format_tokens(row.get("output_tokens", 0))
    summary = row["summary"]
    if status in ("done", "failed", "cancelled"):
        icon = "✓" if status == "done" else "✗"
        label = f"{indent}{icon} {summary}{tokens}"
    else:
        workers = f" [{row['active_workers']}w]" if row["active_workers"] else ""
        label = f"{indent}☐ {summary}{workers}{tokens}"
    style = _TASK_STATUS_STYLES.get(status, "dim")
    if row.get("kind") == "research":
        style = "purple"
    line = Text(label, style=style, no_wrap=True)
    if tokens:
        line.stylize("grey50", len(label) - len(tokens))
    return line
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_app_new.py -v -k "branches or single_target or null_target"`
Expected: PASS

- [ ] **Step 5: Run full test suite**

Run: `pytest`
Expected: ALL PASS

- [ ] **Step 6: Commit**

```bash
git add -A
git commit -m "feat: adaptive branch tree in task queue display"
```

---

### Task 9: App — /merge Command

**Files:**
- Modify: `src/master/app.py:353-381`
- Test: `tests/test_app_new.py`

**Interfaces:**
- Consumes: `WorktreeManager.resolve_worktree()` (Task 2), `WorktreeManager.rebase()`, `WorktreeManager.fast_forward()`
- Produces: `/merge <source> <target>` command that rebases and ff-merges

- [ ] **Step 1: Write failing tests**

Add to `tests/test_app_new.py`:

```python
@pytest.mark.asyncio
async def test_merge_command_calls_rebase_and_ff(tmp_path, app_fixture):
    app = app_fixture
    source_wt = tmp_path / "v3"
    target_wt = tmp_path / "main_wt"
    source_wt.mkdir()
    target_wt.mkdir()

    app._worktrees = AsyncMock(spec=WorktreeManager)
    app._worktrees.resolve_worktree = AsyncMock(side_effect=[source_wt, target_wt])
    app._worktrees.rebase = AsyncMock(return_value=RebaseResult(success=True, conflicts=[]))
    app._worktrees.fast_forward = AsyncMock(return_value=["a.py"])

    await app._handle_command("/merge v3 main")

    app._worktrees.resolve_worktree.assert_any_call(ANY, "v3")
    app._worktrees.resolve_worktree.assert_any_call(ANY, "main")
    app._worktrees.rebase.assert_called_once()
    app._worktrees.fast_forward.assert_called_once()


@pytest.mark.asyncio
async def test_merge_command_reports_conflict(tmp_path, app_fixture):
    app = app_fixture
    source_wt = tmp_path / "v3"
    target_wt = tmp_path / "main_wt"
    source_wt.mkdir()
    target_wt.mkdir()

    app._worktrees = AsyncMock(spec=WorktreeManager)
    app._worktrees.resolve_worktree = AsyncMock(side_effect=[source_wt, target_wt])
    app._worktrees.rebase = AsyncMock(
        return_value=RebaseResult(success=False, conflicts=["conflict in a.py"]),
    )

    await app._handle_command("/merge v3 main")

    app._worktrees.fast_forward.assert_not_called()


@pytest.mark.asyncio
async def test_merge_command_requires_two_args(tmp_path, app_fixture):
    app = app_fixture
    app._worktrees = AsyncMock(spec=WorktreeManager)
    app._bus = AsyncMock(spec=EventBus)
    app._bus.emit = AsyncMock()

    await app._handle_command("/merge v3")

    app._worktrees.resolve_worktree.assert_not_called()


@pytest.mark.asyncio
async def test_merge_command_reports_missing_worktree(tmp_path, app_fixture):
    app = app_fixture
    app._worktrees = AsyncMock(spec=WorktreeManager)
    app._worktrees.resolve_worktree = AsyncMock(return_value=None)

    await app._handle_command("/merge v3 main")

    app._worktrees.rebase.assert_not_called()
```

Add required imports at top of test file: `from master.worktree.manager import RebaseResult, WorktreeManager`

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_app_new.py -v -k "merge_command"`
Expected: FAIL

- [ ] **Step 3: Implement /merge command**

In `src/master/app.py`, add the merge handler in `_handle_command` (before the unknown command fallback):

```python
if cmd == "/merge":
    await self._handle_merge(command)
    return
```

Add the `_handle_merge` method:

```python
async def _handle_merge(self, command: str) -> None:
    parts = command.split()
    if len(parts) != 3:
        if self._tui:
            self._tui.add_event(None, "usage: /merge <source_branch> <target_branch>")
        return

    source_branch = parts[1]
    target_branch = parts[2]

    if not self._worktrees or not self._config.projects:
        return

    project_path = self._config.projects[0].path
    source_path = await self._worktrees.resolve_worktree(project_path, source_branch)
    if not source_path:
        if self._tui:
            self._tui.add_event(None, f"✗ no worktree found for branch {source_branch!r}")
        return

    target_path = await self._worktrees.resolve_worktree(project_path, target_branch)
    if not target_path:
        if self._tui:
            self._tui.add_event(None, f"✗ no worktree found for branch {target_branch!r}")
        return

    merge_id = f"merge-{source_branch}-{target_branch}"
    rebase_result = await self._worktrees.rebase(source_path, merge_id, onto=target_branch)
    if not rebase_result.success:
        if self._tui:
            self._tui.add_event(
                None, f"✗ rebase {source_branch} onto {target_branch} failed: {rebase_result.conflicts}",
            )
        return

    changed = await self._worktrees.fast_forward(target_path, source_path, merge_id)
    if self._tui:
        self._tui.add_event(
            None, f"✓ merged {source_branch} → {target_branch} ({len(changed)} files)",
        )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_app_new.py -v -k "merge_command"`
Expected: PASS

- [ ] **Step 5: Run full test suite**

Run: `pytest`
Expected: ALL PASS

- [ ] **Step 6: Lint**

Run: `ruff check .`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add -A
git commit -m "feat: /merge command for rebasing and ff-merging between worktree branches"
```
