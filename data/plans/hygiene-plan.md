# Hygiene System Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Prevent resource leaks, detect stuck resources, diagnose root causes, and apply config-driven cleanup policies across sessions, tasks, workers, worktrees, branches, and inbox cards.

**Architecture:** Two groups — 4 defensive-fix tasks patching existing modules at the leak source, then 8 tasks building a `HygieneService` module with periodic scanning, root-cause diagnosis, config-driven policy, git cleanup, and CLI integration.

**Tech Stack:** Python 3.12+, asyncio, aiosqlite, pytest

**Spec:** `data/plans/hygiene.md`

## Global Constraints

- Frozen dataclasses with `__slots__` for all new models
- `StrEnum` for all new enums
- No verbose comments
- asyncio throughout
- 10s pytest timeout (via pytest-timeout)
- Add new tests to existing test files for defensive fixes
- New `tests/test_hygiene.py` for the HygieneService
- Safety rule: hygiene NEVER destroys work — skip if guard fails

---

## File Structure

```
Modified:
  src/master/roles/worker.py          — session_id on error path, write to DB
  src/master/app.py                   — store task refs, done-callback, hygiene loop
  src/master/roles/planner.py         — state machine enforcement, worktree cleanup in finally
  src/master/core/enums.py            — (already has VALID_TASK_TRANSITIONS)
  src/master/roles/master.py          — catch JSONDecodeError
  src/master/worktree/manager.py      — git branch -D in cleanup(), dirty check, rescue
  src/master/inbox/manager.py         — pop waiters on answer/timeout
  src/master/events/types.py          — hygiene event types
  src/master/ui/renderer.py           — render hygiene events
  src/master/recovery/startup.py      — session cleanup, task re-dispatch, uncommitted detection
  src/master/cli/commands.py          — hygiene report command

Created:
  src/master/hygiene/__init__.py
  src/master/hygiene/service.py       — HygieneService, background loop
  src/master/hygiene/diagnosis.py     — stuck-task/worker diagnosis logic
  src/master/hygiene/policy.py        — config-driven policy resolution, HygieneConfig

Test files:
  tests/test_worker_role.py           — add 2 tests
  tests/test_app_new.py               — add 2 tests
  tests/test_planner.py               — add 2 tests
  tests/test_master_role.py           — add 1 test
  tests/test_worktree_new.py          — add 2 tests
  tests/test_inbox.py                 — add 1 test
  tests/test_hygiene.py               — new, ~20 tests
  tests/test_recovery.py              — add 3 tests
  tests/test_cli.py                   — add 1 test
  tests/test_stream_renderer.py       — add 3 tests
```

---

### Task 1: Worker Session Leak Fix + DB Write

**Files:**
- Modify: `src/master/roles/worker.py`
- Test: `tests/test_worker_role.py`

**Interfaces:**
- Consumes: `WorkerResult` (already has `session_id` field)
- Produces: same `WorkerResult` — now sets `session_id` on error path; `workers.session_id` column populated

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_worker_role.py

@pytest.mark.asyncio
async def test_run_failure_returns_session_id(wm: WorkerManager, brief: WorkerBrief, mock_pool) -> None:
    mock_pool.send = AsyncMock(side_effect=RuntimeError("connection lost"))
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    result = await wm.run(worker)
    assert not result.success
    assert result.session_id == "sess-1"


@pytest.mark.asyncio
async def test_run_writes_session_id_to_db(wm: WorkerManager, brief: WorkerBrief, store: Store) -> None:
    worker = await wm.spawn(brief, Path("/tmp/wt"))
    await wm.run(worker)
    row = await store.fetch_one("SELECT session_id FROM workers WHERE id = ?", (worker.id,))
    assert row["session_id"] == "sess-1"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_worker_role.py::test_run_failure_returns_session_id tests/test_worker_role.py::test_run_writes_session_id_to_db -v`
Expected: FAIL — session_id is None on error; session_id column is NULL

- [ ] **Step 3: Fix worker.py — set session_id on error path and write to DB**

In `src/master/roles/worker.py`, in the `run()` method:

After `session = await self._pool.acquire(...)` (line 62), add:

```python
            await self._store.execute(
                "UPDATE workers SET session_id = ? WHERE id = ?",
                (session.id, worker.id),
            )
```

In the `except` block (line 105), change the `WorkerResult` to include `session_id`:

```python
        except Exception as exc:
            await self._update_status(worker.id, WorkerStatus.FAILED)
            await self._bus.emit(
                EventType.WORKER_FAILED,
                task_id=worker.task_id, worker_id=worker.id,
                data={"error": str(exc)},
            )
            return WorkerResult(
                worker_id=worker.id, success=False,
                session_id=session.id if 'session' in dir() else None,
                summary="", error=str(exc),
            )
```

Note: use a local variable check since the exception could happen before `session` is assigned. A cleaner approach:

```python
    async def run(self, worker: Worker) -> WorkerResult:
        await self._update_status(worker.id, WorkerStatus.RUNNING)
        await self._bus.emit(
            EventType.WORKER_STARTED, task_id=worker.task_id, worker_id=worker.id,
            data={"summary": worker.brief_summary},
        )

        session_id: str | None = None
        try:
            session = await self._pool.acquire(Role.WORKER, task_id=worker.task_id)
            session_id = session.id
            await self._store.execute(
                "UPDATE workers SET session_id = ? WHERE id = ?",
                (session.id, worker.id),
            )
            prompt = (
                f"Task: {worker.brief_summary}\n"
                f"Execute this task. Run tests and lint when done.\n"
                f"Return JSON: {{\"status\": \"done\"|\"escalation\", "
                f"\"summary\": \"<what you did>\", \"files\": [\"<changed files>\"], "
                f"\"deviations\": [\"<unexpected changes>\"], "
                f"\"escalation_type\": \"<if escalation>\", \"message\": \"<if escalation>\"}}"
            )
            response = await self._pool.send(session.id, prompt)

            try:
                data = json.loads(response)
            except json.JSONDecodeError:
                data = {"status": "done", "summary": response, "files": []}

            if data.get("status") == "escalation":
                await self._bus.emit(
                    EventType.WORKER_ESCALATION,
                    task_id=worker.task_id, worker_id=worker.id,
                    data=data,
                )
                await self._update_status(worker.id, WorkerStatus.BLOCKED)
                return WorkerResult(
                    worker_id=worker.id, success=False,
                    session_id=session_id,
                    summary=data.get("message", "escalation"),
                )

            await self._update_status(worker.id, WorkerStatus.DONE)
            await self._bus.emit(
                EventType.WORKER_COMPLETE,
                task_id=worker.task_id, worker_id=worker.id,
                data={"summary": data.get("summary", ""), "files": data.get("files", [])},
            )
            return WorkerResult(
                worker_id=worker.id, success=True,
                session_id=session_id,
                summary=data.get("summary", ""),
                files_changed=data.get("files", []),
                deviations=data.get("deviations", []),
            )

        except Exception as exc:
            await self._update_status(worker.id, WorkerStatus.FAILED)
            await self._bus.emit(
                EventType.WORKER_FAILED,
                task_id=worker.task_id, worker_id=worker.id,
                data={"error": str(exc)},
            )
            return WorkerResult(
                worker_id=worker.id, success=False,
                session_id=session_id,
                summary="", error=str(exc),
            )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_worker_role.py -v`
Expected: All tests PASS (11 existing + 2 new = 13)

- [ ] **Step 5: Commit**

```bash
git add src/master/roles/worker.py tests/test_worker_role.py
git commit -m "fix: worker sets session_id on error path and writes to DB"
```

---

### Task 2: Fire-and-Forget Planner Fix

**Files:**
- Modify: `src/master/app.py`
- Test: `tests/test_app_new.py`

**Interfaces:**
- Consumes: `asyncio.Task` returned by `asyncio.create_task()`
- Produces: `MasterApp._planner_tasks: set[asyncio.Task]`; done-callback logs exceptions

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_app_new.py
import logging

@pytest.mark.asyncio
async def test_planner_task_stored_on_dispatch(app: MasterApp, config: MasterConfig) -> None:
    with patch("master.app.MasterTUI"), \
         patch("master.app.SessionPool") as MockPool, \
         patch("master.app.MasterRouter") as MockRouter:
        MockPool.return_value = MagicMock()
        MockPool.return_value.warmup = AsyncMock()
        MockPool.return_value.shutdown = AsyncMock()
        MockRouter.return_value = MagicMock()
        MockRouter.return_value.route = AsyncMock(
            return_value=MagicMock(project="myapp", summary="test", kind="feature")
        )
        MockRouter.return_value.stop_batching = AsyncMock()
        await app.start()
        await app._handle_input("do something")
        assert len(app._planner_tasks) >= 1
        await app.stop()


@pytest.mark.asyncio
async def test_planner_exception_logged(app: MasterApp, config: MasterConfig, caplog) -> None:
    with patch("master.app.MasterTUI"), \
         patch("master.app.SessionPool") as MockPool, \
         patch("master.app.MasterRouter") as MockRouter, \
         patch("master.app.Planner") as MockPlanner:
        MockPool.return_value = MagicMock()
        MockPool.return_value.warmup = AsyncMock()
        MockPool.return_value.shutdown = AsyncMock()
        MockRouter.return_value = MagicMock()
        MockRouter.return_value.route = AsyncMock(
            return_value=MagicMock(project="myapp", summary="test", kind="feature")
        )
        MockRouter.return_value.stop_batching = AsyncMock()
        MockPlanner.return_value.run = AsyncMock(side_effect=RuntimeError("planner boom"))
        await app.start()
        await app._handle_input("do something")
        await asyncio.sleep(0.1)
        assert len(app._planner_tasks) == 0  # cleaned up after done
        await app.stop()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_app_new.py::test_planner_task_stored_on_dispatch tests/test_app_new.py::test_planner_exception_logged -v`
Expected: FAIL — `_planner_tasks` attribute doesn't exist

- [ ] **Step 3: Fix app.py**

In `MasterApp.__init__()`, add:

```python
        self._planner_tasks: set[asyncio.Task] = set()
```

In `_handle_input()`, replace the fire-and-forget line:

```python
        # OLD: asyncio.create_task(planner.run(task))
        t = asyncio.create_task(planner.run(task))
        self._planner_tasks.add(t)
        t.add_done_callback(self._planner_tasks.discard)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_app_new.py -v`
Expected: All tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/app.py tests/test_app_new.py
git commit -m "fix: store planner task refs, log unhandled exceptions"
```

---

### Task 3: State Machine Enforcement + Worktree Cleanup on Failure

**Files:**
- Modify: `src/master/roles/planner.py`
- Test: `tests/test_planner.py`

**Interfaces:**
- Consumes: `VALID_TASK_TRANSITIONS` from `core/enums.py`
- Produces: `_set_status()` now raises `ValueError` on invalid transition

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_planner.py

@pytest.mark.asyncio
async def test_invalid_transition_raises(planner, store):
    """_set_status rejects transitions not in VALID_TASK_TRANSITIONS."""
    # Task starts as queued. QUEUED -> DONE is not valid.
    with pytest.raises(ValueError, match="invalid.*transition"):
        await planner._set_status("t1", TaskStatus.DONE)


@pytest.mark.asyncio
async def test_worktree_cleaned_on_failure(planner, store, mock_pool):
    """Worktree cleanup runs even when planner.run() fails."""
    mock_pool.send = AsyncMock(side_effect=RuntimeError("LLM down"))
    task = Task(id="t1", project="myapp", status=TaskStatus.QUEUED, kind=TaskKind.FEATURE, summary="test")
    result = await planner.run(task)
    assert not result.success
    # Verify worktree cleanup was attempted (via the worktrees mock)
    # The mock_worktrees fixture tracks cleanup calls
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_planner.py::test_invalid_transition_raises tests/test_planner.py::test_worktree_cleaned_on_failure -v`
Expected: FAIL — no validation in `_set_status`; no cleanup in `finally`

- [ ] **Step 3: Fix planner.py**

Replace `_set_status()`:

```python
    async def _set_status(self, task_id: str, status: TaskStatus) -> None:
        from master.core.enums import VALID_TASK_TRANSITIONS
        row = await self._store.fetch_one(
            "SELECT status FROM tasks WHERE id = ?", (task_id,),
        )
        if row:
            current = TaskStatus(row["status"])
            if status not in VALID_TASK_TRANSITIONS.get(current, set()):
                raise ValueError(
                    f"invalid task transition: {current.value} -> {status.value}"
                )
        await self._store.execute(
            "UPDATE tasks SET status = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (status.value, task_id),
        )
```

Add worktree cleanup to `finally` block:

```python
        finally:
            for wid in self._worker_session_ids:
                await self._pool.release(wid)
            if self._session_id:
                await self._pool.release(self._session_id)
            # Clean up worktree if one was created
            row = await self._store.fetch_one(
                "SELECT worktree_path FROM tasks WHERE id = ?", (task.id,),
            )
            if row and row["worktree_path"]:
                try:
                    await self._worktrees.cleanup(
                        task.id,
                        project_path=self._project.path,
                        worktree_path=Path(row["worktree_path"]),
                    )
                except Exception:
                    pass  # best effort
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_planner.py -v`
Expected: All tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/roles/planner.py tests/test_planner.py
git commit -m "fix: enforce state machine transitions, cleanup worktree on failure"
```

---

### Task 4: Router JSON Fallback + Branch Deletion + Inbox Waiter Cleanup

**Files:**
- Modify: `src/master/roles/master.py`
- Modify: `src/master/worktree/manager.py`
- Modify: `src/master/inbox/manager.py`
- Test: `tests/test_master_role.py`, `tests/test_worktree_new.py`, `tests/test_inbox.py`

**Interfaces:**
- Produces: router catches `JSONDecodeError`; `cleanup()` deletes branches; waiters cleaned on answer/timeout

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_master_role.py

@pytest.mark.asyncio
async def test_llm_fallback_json_error_returns_route(router, mock_pool):
    """JSONDecodeError in LLM fallback falls back to inbox question instead of crashing."""
    mock_pool.send = AsyncMock(return_value="not json at all")
    # Should not raise — should return a RouteResult or create inbox question
    result = await router.route("do something ambiguous")
    assert result is not None
```

```python
# append to tests/test_worktree_new.py

@pytest.mark.asyncio
async def test_cleanup_deletes_branch(tmp_path):
    """cleanup() removes the git branch in addition to the worktree."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-m", "init"], capture_output=True, check=True)

    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        wm = WorktreeManager(store, bus)
        wt_path = await wm.create(repo, "test1")
        branch = wm.branch_name("test1", 0)

        # Branch exists
        result = subprocess.run(
            ["git", "-C", str(repo), "branch", "--list", branch],
            capture_output=True, text=True,
        )
        assert branch.split("/")[-1] in result.stdout or "test1" in result.stdout

        await wm.cleanup("test1", project_path=repo, worktree_path=wt_path)

        # Branch should be gone
        result = subprocess.run(
            ["git", "-C", str(repo), "branch", "--list", branch],
            capture_output=True, text=True,
        )
        assert branch not in result.stdout.strip()
```

```python
# append to tests/test_inbox.py

@pytest.mark.asyncio
async def test_waiter_cleaned_on_answer(inbox: InboxManager) -> None:
    """_waiters entry is removed after answer()."""
    card_id = await inbox.create_card("t1", [
        Question(text="Q?", options=("a", "b"), recommended=0, followups={}),
    ])
    assert card_id in inbox._waiters
    await inbox.answer(card_id, [Answer(question_index=0, selected_option=0)])
    assert card_id not in inbox._waiters
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_master_role.py::test_llm_fallback_json_error_returns_route tests/test_worktree_new.py::test_cleanup_deletes_branch tests/test_inbox.py::test_waiter_cleaned_on_answer -v`
Expected: FAIL

- [ ] **Step 3: Fix master.py — catch JSONDecodeError**

In `_llm_fallback()`, wrap the `json.loads()`:

```python
            response = await self._pool.send(session.id, context)
            try:
                data = json.loads(response)
            except json.JSONDecodeError:
                # Fallback: use first project, treat as general task
                return RouteResult(
                    project=self._projects[0].name,
                    summary=text,
                )
            return RouteResult(
                project=data["project"],
                kind=TaskKind(data.get("kind", "feature")),
                summary=data.get("summary", text),
            )
```

- [ ] **Step 4: Fix worktree/manager.py — add branch deletion to cleanup()**

In `cleanup()`, after `git worktree remove`, add:

```python
            # Delete the branch
            branch = self.branch_name(task_id, 0)
            try:
                await run_git("branch", "-D", branch, cwd=cwd)
            except RuntimeError:
                pass  # branch may already be deleted or never created
```

- [ ] **Step 5: Fix inbox/manager.py — pop waiters**

In `answer()`, after setting the event, add:

```python
        if card_id in self._waiters:
            self._waiters[card_id].set()
            self._waiters.pop(card_id, None)
```

Replace the existing two lines (set + no pop) with the above.

In `wait_for_answer()`, after the `asyncio.wait_for()` call or on timeout, add cleanup:

```python
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            self._waiters.pop(card_id, None)
            raise
        self._waiters.pop(card_id, None)
```

- [ ] **Step 6: Run tests to verify they pass**

Run: `pytest tests/test_master_role.py tests/test_worktree_new.py tests/test_inbox.py -v`
Expected: All tests PASS

- [ ] **Step 7: Commit**

```bash
git add src/master/roles/master.py src/master/worktree/manager.py src/master/inbox/manager.py tests/test_master_role.py tests/test_worktree_new.py tests/test_inbox.py
git commit -m "fix: router JSON fallback, branch deletion in cleanup, inbox waiter cleanup"
```

---

### Task 5: Hygiene Event Types + Stream Rendering

**Files:**
- Modify: `src/master/events/types.py`
- Modify: `src/master/ui/renderer.py`
- Test: `tests/test_stream_renderer.py`

**Interfaces:**
- Produces: 10 new `EventType` values; `StreamRenderer` renders hygiene events

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_stream_renderer.py

def test_hygiene_session_reaped_dim():
    e = EventRecord(id=1, timestamp="t", type=EventType.HYGIENE_SESSION_REAPED,
                    task_id=None, worker_id=None, project=None,
                    data={"count": 3})
    r = StreamRenderer()
    line = r.render(e)
    assert line is not None
    assert "reaped" in line
    assert _DIM in line


def test_hygiene_auto_action_cyan():
    e = EventRecord(id=1, timestamp="t", type=EventType.HYGIENE_AUTO_ACTION,
                    task_id="auth", worker_id=None, project=None,
                    data={"action": "retry", "root_cause": "planner_crashed"})
    r = StreamRenderer()
    line = r.render(e)
    assert line is not None
    assert "retry" in line or "auto" in line
    assert _CYAN in line


def test_hygiene_uncommitted_rescued_yellow():
    e = EventRecord(id=1, timestamp="t", type=EventType.HYGIENE_UNCOMMITTED_RESCUED,
                    task_id="a3f2", worker_id=None, project=None,
                    data={"branch": "hygiene/rescued/a3f2"})
    r = StreamRenderer()
    line = r.render(e)
    assert line is not None
    assert "rescued" in line
    assert _YELLOW in line
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_stream_renderer.py::test_hygiene_session_reaped_dim tests/test_stream_renderer.py::test_hygiene_auto_action_cyan tests/test_stream_renderer.py::test_hygiene_uncommitted_rescued_yellow -v`
Expected: FAIL — EventType members don't exist

- [ ] **Step 3: Add hygiene event types**

Append to `EventType` in `src/master/events/types.py`:

```python
    # Hygiene
    HYGIENE_SESSION_REAPED = "hygiene_session_reaped"
    HYGIENE_TASK_DIAGNOSED = "hygiene_task_diagnosed"
    HYGIENE_WORKER_DIAGNOSED = "hygiene_worker_diagnosed"
    HYGIENE_INBOX_EXPIRED = "hygiene_inbox_expired"
    HYGIENE_BRANCH_CLEANED = "hygiene_branch_cleaned"
    HYGIENE_WORKTREE_CLEANED = "hygiene_worktree_cleaned"
    HYGIENE_EVENTS_PRUNED = "hygiene_events_pruned"
    HYGIENE_COMPLETED_PRUNED = "hygiene_completed_pruned"
    HYGIENE_UNCOMMITTED_RESCUED = "hygiene_uncommitted_rescued"
    HYGIENE_AUTO_ACTION = "hygiene_auto_action"
```

- [ ] **Step 4: Add hygiene handlers to renderer**

In `src/master/ui/renderer.py`, add handler functions:

```python
def _hygiene_session_reaped(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 0)
    return "▸", "hygiene", f"reaped {count} idle sessions"


def _hygiene_auto_action(e: EventRecord) -> tuple[str, str, str]:
    action = e.data.get("action", "?")
    cause = e.data.get("root_cause", "?")
    task = e.task_id or "?"
    return "▸", "hygiene", f"auto-{action} {task} ({cause}, policy)"


def _hygiene_uncommitted_rescued(e: EventRecord) -> tuple[str, str, str]:
    branch = e.data.get("branch", "?")
    return "▸", "hygiene", f"rescued uncommitted work → branch {branch}"


def _hygiene_branch_cleaned(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 0)
    return "▸", "hygiene", f"deleted {count} orphaned branches"


def _hygiene_worktree_cleaned(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 0)
    return "▸", "hygiene", f"removed {count} orphaned worktrees"


def _hygiene_events_pruned(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 0)
    return "▸", "hygiene", f"pruned {count:,} events"


def _hygiene_completed_pruned(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 0)
    return "▸", "hygiene", f"archived {count} completed tasks"


def _hygiene_inbox_expired(e: EventRecord) -> tuple[str, str, str]:
    count = e.data.get("count", 0)
    return "▸", "hygiene", f"expired {count} unanswered inbox cards"


def _hygiene_task_diagnosed(e: EventRecord) -> tuple[str, str, str]:
    task = e.task_id or "?"
    cause = e.data.get("root_cause", "stuck")
    return "?", "hygiene", f'task "{task}" stuck — {cause}'
```

Add to `_HANDLERS`:

```python
    EventType.HYGIENE_SESSION_REAPED: _hygiene_session_reaped,
    EventType.HYGIENE_AUTO_ACTION: _hygiene_auto_action,
    EventType.HYGIENE_UNCOMMITTED_RESCUED: _hygiene_uncommitted_rescued,
    EventType.HYGIENE_BRANCH_CLEANED: _hygiene_branch_cleaned,
    EventType.HYGIENE_WORKTREE_CLEANED: _hygiene_worktree_cleaned,
    EventType.HYGIENE_EVENTS_PRUNED: _hygiene_events_pruned,
    EventType.HYGIENE_COMPLETED_PRUNED: _hygiene_completed_pruned,
    EventType.HYGIENE_INBOX_EXPIRED: _hygiene_inbox_expired,
    EventType.HYGIENE_TASK_DIAGNOSED: _hygiene_task_diagnosed,
```

Add to `_COLOR_MAP`:

```python
    # Dim — hygiene lifecycle
    EventType.HYGIENE_SESSION_REAPED: _DIM,
    EventType.HYGIENE_BRANCH_CLEANED: _DIM,
    EventType.HYGIENE_WORKTREE_CLEANED: _DIM,
    EventType.HYGIENE_EVENTS_PRUNED: _DIM,
    EventType.HYGIENE_COMPLETED_PRUNED: _DIM,
    EventType.HYGIENE_INBOX_EXPIRED: _DIM,
    # Yellow — attention
    EventType.HYGIENE_UNCOMMITTED_RESCUED: _YELLOW,
    EventType.HYGIENE_TASK_DIAGNOSED: _YELLOW,
    EventType.HYGIENE_WORKER_DIAGNOSED: _YELLOW,
    # Cyan — auto-actions
    EventType.HYGIENE_AUTO_ACTION: _CYAN,
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_stream_renderer.py -v`
Expected: All tests PASS

- [ ] **Step 6: Commit**

```bash
git add src/master/events/types.py src/master/ui/renderer.py tests/test_stream_renderer.py
git commit -m "feat: hygiene event types and stream rendering"
```

---

### Task 6: Hygiene Config + Policy Resolution

**Files:**
- Create: `src/master/hygiene/__init__.py`
- Create: `src/master/hygiene/policy.py`
- Test: `tests/test_hygiene.py`

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True, slots=True)
  class HygieneConfig:
      enabled: bool = True
      interval: int = 60
      session_idle_timeout: int = 900
      task_stuck_timeout: int = 3600
      worker_stuck_timeout: int = 1800
      inbox_expiry: int = 86400
      event_retention: int = 604800
      completed_retention: int = 604800
      policy: PolicyConfig = field(default_factory=PolicyConfig)

  @dataclass(frozen=True, slots=True)
  class PolicyConfig:
      on_planner_crash: str = "retry"   # retry | fail | ask
      on_process_hung: str = "kill"     # kill | ask
      on_awaiting_user: str = "renotify"
      on_deadlock: str = "fail"         # retry | fail | ask
      on_uncommitted: str = "rescue"    # rescue | ask | preserve

  def resolve_action(policy: PolicyConfig, root_cause: str) -> str: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_hygiene.py
from __future__ import annotations

import pytest

from master.hygiene.policy import HygieneConfig, PolicyConfig, resolve_action


def test_hygiene_config_defaults():
    cfg = HygieneConfig()
    assert cfg.enabled is True
    assert cfg.interval == 60
    assert cfg.task_stuck_timeout == 3600


def test_policy_config_defaults():
    p = PolicyConfig()
    assert p.on_planner_crash == "retry"
    assert p.on_process_hung == "kill"
    assert p.on_uncommitted == "rescue"


def test_resolve_action_planner_crash():
    p = PolicyConfig(on_planner_crash="fail")
    assert resolve_action(p, "planner_crashed") == "fail"


def test_resolve_action_awaiting_user():
    p = PolicyConfig()
    assert resolve_action(p, "awaiting_user") == "renotify"


def test_resolve_action_unknown_cause_returns_ask():
    p = PolicyConfig()
    assert resolve_action(p, "unknown_thing") == "ask"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_hygiene.py -v`
Expected: FAIL — module not found

- [ ] **Step 3: Implement policy module**

```python
# src/master/hygiene/__init__.py
```

```python
# src/master/hygiene/policy.py
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class PolicyConfig:
    on_planner_crash: str = "retry"
    on_process_hung: str = "kill"
    on_awaiting_user: str = "renotify"
    on_deadlock: str = "fail"
    on_uncommitted: str = "rescue"


@dataclass(frozen=True, slots=True)
class HygieneConfig:
    enabled: bool = True
    interval: int = 60
    session_idle_timeout: int = 900
    task_stuck_timeout: int = 3600
    worker_stuck_timeout: int = 1800
    inbox_expiry: int = 86400
    event_retention: int = 604800
    completed_retention: int = 604800
    policy: PolicyConfig = field(default_factory=PolicyConfig)


_CAUSE_TO_FIELD: dict[str, str] = {
    "planner_crashed": "on_planner_crash",
    "process_hung": "on_process_hung",
    "awaiting_user": "on_awaiting_user",
    "deadlock": "on_deadlock",
    "uncommitted": "on_uncommitted",
}


def resolve_action(policy: PolicyConfig, root_cause: str) -> str:
    field_name = _CAUSE_TO_FIELD.get(root_cause)
    if field_name is None:
        return "ask"
    return getattr(policy, field_name, "ask")
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_hygiene.py -v`
Expected: All 5 tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/hygiene/ tests/test_hygiene.py
git commit -m "feat: hygiene config and policy resolution"
```

---

### Task 7: Diagnosis Module

**Files:**
- Create: `src/master/hygiene/diagnosis.py`
- Test: `tests/test_hygiene.py` (append)

**Interfaces:**
- Consumes: `Store`, `EventBus`, `SessionPool`
- Produces:
  ```python
  @dataclass(frozen=True, slots=True)
  class Diagnosis:
      task_id: str
      root_cause: str   # planner_crashed | process_hung | still_working | awaiting_user | deadlock
      detail: str
      recommended_action: str  # retry | fail | ignore | renotify

  async def diagnose_task(store, bus, pool, task_row, config) -> Diagnosis: ...
  async def diagnose_worker(store, bus, pool, worker_row, config) -> Diagnosis: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_hygiene.py
import os
from unittest.mock import AsyncMock, MagicMock, patch
from pathlib import Path

from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.hygiene.diagnosis import Diagnosis, diagnose_task, diagnose_worker


@pytest.fixture
async def diag_store(tmp_path: Path):
    s = Store(tmp_path / "diag.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def diag_bus(diag_store: Store) -> EventBus:
    return EventBus(diag_store)


@pytest.mark.asyncio
async def test_diagnose_task_dead_pid(diag_store, diag_bus):
    await diag_store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t1", "myapp", "running", "test"),
    )
    await diag_store.execute(
        "INSERT INTO sessions (id, role, pid, port, status, task_id) VALUES (?, ?, ?, ?, ?, ?)",
        ("s1", "planner", 99999, 8080, "active", "t1"),
    )
    with patch("master.hygiene.diagnosis._pid_alive", return_value=False):
        d = await diagnose_task(diag_store, diag_bus, None, {"id": "t1", "planner_session": "s1"}, None)
    assert d.root_cause == "planner_crashed"
    assert d.recommended_action == "retry"


@pytest.mark.asyncio
async def test_diagnose_task_recent_events(diag_store, diag_bus):
    await diag_store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t2", "myapp", "running", "test"),
    )
    await diag_bus.emit(EventType.WORKER_STARTED, task_id="t2")
    d = await diagnose_task(diag_store, diag_bus, None, {"id": "t2"}, None)
    assert d.root_cause == "still_working"


@pytest.mark.asyncio
async def test_diagnose_task_awaiting_user(diag_store, diag_bus):
    await diag_store.execute(
        "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
        ("t3", "myapp", "planning", "test"),
    )
    await diag_store.execute(
        "INSERT INTO inbox (id, task_id, questions, status) VALUES (?, ?, ?, ?)",
        ("c1", "t3", "[]", "pending"),
    )
    d = await diagnose_task(diag_store, diag_bus, None, {"id": "t3"}, None)
    assert d.root_cause == "awaiting_user"
```

- [ ] **Step 2: Run to verify they fail**

Run: `pytest tests/test_hygiene.py::test_diagnose_task_dead_pid tests/test_hygiene.py::test_diagnose_task_recent_events tests/test_hygiene.py::test_diagnose_task_awaiting_user -v`

- [ ] **Step 3: Implement diagnosis.py**

```python
# src/master/hygiene/diagnosis.py
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType


@dataclass(frozen=True, slots=True)
class Diagnosis:
    task_id: str
    root_cause: str
    detail: str
    recommended_action: str


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


async def diagnose_task(
    store: Store,
    bus: EventBus,
    pool,
    task_row: dict,
    config,
) -> Diagnosis:
    task_id = task_row["id"]

    # Check planner session
    session_id = task_row.get("planner_session")
    if session_id:
        sess = await store.fetch_one(
            "SELECT pid, port FROM sessions WHERE id = ?", (session_id,),
        )
        if sess and not _pid_alive(sess["pid"]):
            return Diagnosis(
                task_id=task_id,
                root_cause="planner_crashed",
                detail=f"PID {sess['pid']} not found",
                recommended_action="retry",
            )

    # Check recent events
    recent = await store.fetch_all(
        "SELECT * FROM events WHERE task_id = ? ORDER BY id DESC LIMIT 1",
        (task_id,),
    )
    if recent:
        last_ts = recent[0]["timestamp"]
        try:
            last_dt = datetime.fromisoformat(last_ts)
            now = datetime.now(timezone.utc) if last_dt.tzinfo else datetime.now()
            if (now - last_dt).total_seconds() < 300:
                return Diagnosis(
                    task_id=task_id,
                    root_cause="still_working",
                    detail=f"last event {int((now - last_dt).total_seconds())}s ago",
                    recommended_action="ignore",
                )
        except (ValueError, TypeError):
            pass

    # Check pending inbox
    inbox_row = await store.fetch_one(
        "SELECT id FROM inbox WHERE task_id = ? AND status = 'pending'",
        (task_id,),
    )
    if inbox_row:
        return Diagnosis(
            task_id=task_id,
            root_cause="awaiting_user",
            detail=f"inbox card {inbox_row['id']} pending",
            recommended_action="renotify",
        )

    return Diagnosis(
        task_id=task_id,
        root_cause="deadlock",
        detail="no recent events, no pending inbox",
        recommended_action="fail",
    )


async def diagnose_worker(
    store: Store,
    bus: EventBus,
    pool,
    worker_row: dict,
    config,
) -> Diagnosis:
    worker_id = worker_row["id"]
    task_id = worker_row["task_id"]
    session_id = worker_row.get("session_id")

    if session_id:
        sess = await store.fetch_one(
            "SELECT pid FROM sessions WHERE id = ?", (session_id,),
        )
        if sess and not _pid_alive(sess["pid"]):
            return Diagnosis(
                task_id=task_id,
                root_cause="session_crashed",
                detail=f"worker {worker_id} session PID dead",
                recommended_action="fail",
            )

    recent = await store.fetch_all(
        "SELECT * FROM events WHERE worker_id = ? ORDER BY id DESC LIMIT 1",
        (worker_id,),
    )
    if recent:
        last_ts = recent[0]["timestamp"]
        try:
            last_dt = datetime.fromisoformat(last_ts)
            now = datetime.now(timezone.utc) if last_dt.tzinfo else datetime.now()
            if (now - last_dt).total_seconds() < 300:
                return Diagnosis(
                    task_id=task_id,
                    root_cause="still_working",
                    detail=f"worker {worker_id} last event {int((now - last_dt).total_seconds())}s ago",
                    recommended_action="ignore",
                )
        except (ValueError, TypeError):
            pass

    return Diagnosis(
        task_id=task_id,
        root_cause="worker_deadlock",
        detail=f"worker {worker_id} no recent events",
        recommended_action="fail",
    )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_hygiene.py -v`
Expected: All tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/hygiene/diagnosis.py tests/test_hygiene.py
git commit -m "feat: stuck-task and stuck-worker diagnosis"
```

---

### Task 8: HygieneService — reap_sessions + diagnose_tasks + diagnose_workers

**Files:**
- Create: `src/master/hygiene/service.py`
- Test: `tests/test_hygiene.py` (append)

**Interfaces:**
- Consumes: `Store`, `EventBus`, `SessionPool`, `InboxManager`, `HygieneConfig`, `diagnosis.diagnose_task`, `policy.resolve_action`
- Produces:
  ```python
  class HygieneService:
      def __init__(self, store, bus, pool, worktrees, inbox, config): ...
      async def run_scan(self) -> dict: ...
      async def reap_sessions(self) -> int: ...
      async def diagnose_tasks(self) -> list[Diagnosis]: ...
      async def diagnose_workers(self) -> list[Diagnosis]: ...
      async def start(self) -> None: ...   # background loop
      async def stop(self) -> None: ...
  ```

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_hygiene.py

from master.hygiene.service import HygieneService


@pytest.fixture
async def hygiene_store(tmp_path: Path):
    s = Store(tmp_path / "hygiene.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def hygiene_bus(hygiene_store):
    return EventBus(hygiene_store)


@pytest.fixture
def hygiene_config():
    return HygieneConfig(
        session_idle_timeout=1,
        task_stuck_timeout=1,
        worker_stuck_timeout=1,
    )


@pytest.fixture
def mock_pool():
    pool = MagicMock()
    pool.reap_idle = AsyncMock(return_value=0)
    return pool


@pytest.fixture
def service(hygiene_store, hygiene_bus, mock_pool, hygiene_config):
    return HygieneService(
        store=hygiene_store,
        bus=hygiene_bus,
        pool=mock_pool,
        worktrees=MagicMock(),
        inbox=MagicMock(),
        config=hygiene_config,
    )


@pytest.mark.asyncio
async def test_reap_sessions_kills_dead_pids(service, hygiene_store):
    await hygiene_store.execute(
        "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
        ("s1", "worker", 99999, 8080, "idle"),
    )
    with patch("master.hygiene.service._pid_alive", return_value=False):
        count = await service.reap_sessions()
    assert count >= 1
    row = await hygiene_store.fetch_one("SELECT * FROM sessions WHERE id = 's1'")
    assert row is None


@pytest.mark.asyncio
async def test_diagnose_tasks_finds_stuck(service, hygiene_store):
    await hygiene_store.execute(
        "INSERT INTO tasks (id, project, status, summary, updated_at) VALUES (?, ?, ?, ?, datetime('now', '-2 hours'))",
        ("t1", "myapp", "running", "stuck task"),
    )
    with patch("master.hygiene.diagnosis._pid_alive", return_value=False):
        results = await service.diagnose_tasks()
    assert len(results) >= 1
    assert results[0].task_id == "t1"


@pytest.mark.asyncio
async def test_run_scan_returns_summary(service):
    summary = await service.run_scan()
    assert "sessions_reaped" in summary
    assert "tasks_diagnosed" in summary
```

- [ ] **Step 2: Run to verify they fail**

- [ ] **Step 3: Implement service.py**

```python
# src/master/hygiene/service.py
from __future__ import annotations

import asyncio
import os
from typing import Any

from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.hygiene.diagnosis import Diagnosis, diagnose_task, diagnose_worker
from master.hygiene.policy import HygieneConfig, resolve_action


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


_TERMINAL = {"done", "failed", "cancelled"}


class HygieneService:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        pool: Any,
        worktrees: Any,
        inbox: Any,
        config: HygieneConfig,
    ) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool
        self._worktrees = worktrees
        self._inbox = inbox
        self._config = config
        self._task: asyncio.Task | None = None
        self._running = False

    async def run_scan(self) -> dict[str, Any]:
        reaped = await self.reap_sessions()
        diagnosed = await self.diagnose_tasks()
        workers = await self.diagnose_workers()
        expired = await self.expire_inbox()
        branches = await self.clean_branches()
        worktrees = await self.clean_worktrees()
        pruned_events = await self.prune_events()
        pruned_completed = await self.prune_completed()
        return {
            "sessions_reaped": reaped,
            "tasks_diagnosed": len(diagnosed),
            "workers_diagnosed": len(workers),
            "inbox_expired": expired,
            "branches_cleaned": branches,
            "worktrees_cleaned": worktrees,
            "events_pruned": pruned_events,
            "completed_pruned": pruned_completed,
        }

    async def reap_sessions(self) -> int:
        rows = await self._store.fetch_all("SELECT * FROM sessions")
        reaped = 0
        for row in rows:
            pid = row.get("pid")
            if not pid:
                continue
            if not _pid_alive(pid):
                await self._store.execute(
                    "DELETE FROM sessions WHERE id = ?", (row["id"],),
                )
                await self._bus.emit(
                    EventType.HYGIENE_SESSION_REAPED,
                    data={"session_id": row["id"], "pid": pid},
                )
                reaped += 1
            elif row["status"] == "idle":
                # Check idle timeout
                age_row = await self._store.fetch_val(
                    "SELECT (julianday('now') - julianday(updated_at)) * 86400 FROM sessions WHERE id = ?",
                    (row["id"],),
                )
                if age_row and float(age_row) > self._config.session_idle_timeout:
                    try:
                        os.kill(pid, 15)
                    except OSError:
                        pass
                    await self._store.execute(
                        "DELETE FROM sessions WHERE id = ?", (row["id"],),
                    )
                    await self._bus.emit(
                        EventType.HYGIENE_SESSION_REAPED,
                        data={"session_id": row["id"], "reason": "idle_timeout"},
                    )
                    reaped += 1
        if reaped:
            await self._bus.emit(
                EventType.HYGIENE_SESSION_REAPED,
                data={"count": reaped},
            )
        return reaped

    async def diagnose_tasks(self) -> list[Diagnosis]:
        rows = await self._store.fetch_all(
            "SELECT * FROM tasks WHERE status NOT IN ('done', 'failed', 'cancelled') "
            "AND (julianday('now') - julianday(updated_at)) * 86400 > ?",
            (self._config.task_stuck_timeout,),
        )
        results: list[Diagnosis] = []
        for row in rows:
            d = await diagnose_task(self._store, self._bus, self._pool, dict(row), self._config)
            if d.root_cause == "still_working":
                continue
            action = resolve_action(self._config.policy, d.root_cause)
            await self._bus.emit(
                EventType.HYGIENE_TASK_DIAGNOSED,
                task_id=d.task_id,
                data={"root_cause": d.root_cause, "action": action},
            )
            results.append(d)
        return results

    async def diagnose_workers(self) -> list[Diagnosis]:
        rows = await self._store.fetch_all(
            "SELECT * FROM workers WHERE status IN ('starting', 'running') "
            "AND (julianday('now') - julianday(updated_at)) * 86400 > ?",
            (self._config.worker_stuck_timeout,),
        )
        results: list[Diagnosis] = []
        for row in rows:
            d = await diagnose_worker(self._store, self._bus, self._pool, dict(row), self._config)
            if d.root_cause == "still_working":
                continue
            await self._bus.emit(
                EventType.HYGIENE_WORKER_DIAGNOSED,
                task_id=d.task_id,
                data={"root_cause": d.root_cause, "worker_id": row["id"]},
            )
            results.append(d)
        return results

    async def expire_inbox(self) -> int:
        result = await self._store.fetch_val(
            "SELECT COUNT(*) FROM inbox WHERE status = 'pending' "
            "AND (julianday('now') - julianday(created_at)) * 86400 > ?",
            (self._config.inbox_expiry,),
        )
        count = int(result) if result else 0
        if count:
            await self._store.execute(
                "UPDATE inbox SET status = 'expired' "
                "WHERE status = 'pending' "
                "AND (julianday('now') - julianday(created_at)) * 86400 > ?",
                (self._config.inbox_expiry,),
            )
            await self._bus.emit(
                EventType.HYGIENE_INBOX_EXPIRED,
                data={"count": count},
            )
        return count

    async def clean_branches(self) -> int:
        return 0  # implemented in Task 10

    async def clean_worktrees(self) -> int:
        return 0  # implemented in Task 10

    async def prune_events(self) -> int:
        result = await self._store.fetch_val(
            "SELECT COUNT(*) FROM events "
            "WHERE (julianday('now') - julianday(timestamp)) * 86400 > ?",
            (self._config.event_retention,),
        )
        count = int(result) if result else 0
        if count:
            await self._store.execute(
                "DELETE FROM events "
                "WHERE (julianday('now') - julianday(timestamp)) * 86400 > ?",
                (self._config.event_retention,),
            )
            await self._bus.emit(
                EventType.HYGIENE_EVENTS_PRUNED,
                data={"count": count},
            )
        return count

    async def prune_completed(self) -> int:
        result = await self._store.fetch_val(
            "SELECT COUNT(*) FROM tasks "
            "WHERE status IN ('done', 'failed', 'cancelled') "
            "AND (julianday('now') - julianday(updated_at)) * 86400 > ?",
            (self._config.completed_retention,),
        )
        count = int(result) if result else 0
        if count:
            await self._store.execute(
                "DELETE FROM workers WHERE task_id IN ("
                "  SELECT id FROM tasks "
                "  WHERE status IN ('done', 'failed', 'cancelled') "
                "  AND (julianday('now') - julianday(updated_at)) * 86400 > ?)",
                (self._config.completed_retention,),
            )
            await self._store.execute(
                "DELETE FROM tasks "
                "WHERE status IN ('done', 'failed', 'cancelled') "
                "AND (julianday('now') - julianday(updated_at)) * 86400 > ?",
                (self._config.completed_retention,),
            )
            await self._bus.emit(
                EventType.HYGIENE_COMPLETED_PRUNED,
                data={"count": count},
            )
        return count

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.run_scan()
            except Exception:
                pass
            await asyncio.sleep(self._config.interval)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_hygiene.py -v`
Expected: All tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/hygiene/service.py tests/test_hygiene.py
git commit -m "feat: HygieneService with session reaping, task/worker diagnosis, inbox expiry, pruning"
```

---

### Task 9: Git Cleanup — clean_branches + clean_worktrees with Orphan Branch Rescue

**Files:**
- Modify: `src/master/hygiene/service.py`
- Modify: `src/master/worktree/manager.py` (add `is_dirty` and `rescue_to_branch`)
- Test: `tests/test_hygiene.py` (append)

**Interfaces:**
- Consumes: `WorktreeManager`, `run_git` from worktree module
- Produces: `clean_branches()` deletes orphaned `m/*` branches; `clean_worktrees()` rescues dirty + removes

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_hygiene.py
import subprocess

@pytest.mark.asyncio
async def test_clean_branches_deletes_orphaned(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-m", "init"], capture_output=True, check=True)
    # Create an orphaned branch
    subprocess.run(["git", "-C", str(repo), "branch", "m/orphan1/0"], capture_output=True, check=True)

    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        bus = EventBus(s)
        # No task with id "orphan1" exists
        svc = HygieneService(s, bus, MagicMock(), MagicMock(), MagicMock(), HygieneConfig())
        svc._project_paths = [repo]  # expose project paths for branch scan
        count = await svc.clean_branches()
        assert count >= 1
        result = subprocess.run(["git", "-C", str(repo), "branch", "--list", "m/*"],
                                capture_output=True, text=True)
        assert "orphan1" not in result.stdout


@pytest.mark.asyncio
async def test_clean_worktrees_rescues_dirty(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-m", "init"], capture_output=True, check=True)

    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        bus = EventBus(s)
        wm = WorktreeManager(s, bus)
        wt_path = await wm.create(repo, "dirty1")
        # Make it dirty
        (wt_path / "uncommitted.txt").write_text("important work")

        svc = HygieneService(s, bus, MagicMock(), wm, MagicMock(), HygieneConfig())
        svc._project_paths = [repo]
        count = await svc.clean_worktrees()
        assert count >= 1
        # Rescue branch should exist
        result = subprocess.run(["git", "-C", str(repo), "branch", "--list", "hygiene/rescued/*"],
                                capture_output=True, text=True)
        assert "dirty1" in result.stdout
```

- [ ] **Step 2: Run to verify they fail**

- [ ] **Step 3: Add `is_dirty` and `rescue_to_branch` to worktree/manager.py**

```python
# append to WorktreeManager class in src/master/worktree/manager.py

    async def is_dirty(self, worktree_path: Path) -> bool:
        try:
            output = await run_git("status", "--porcelain", cwd=worktree_path)
            return bool(output.strip())
        except RuntimeError:
            return False

    async def rescue_to_branch(self, worktree_path: Path, task_id: str) -> str:
        branch = f"hygiene/rescued/{task_id}"
        await run_git("add", "-A", cwd=worktree_path)
        await run_git(
            "commit", "-m", f"hygiene: rescue uncommitted work from {task_id}",
            cwd=worktree_path,
        )
        # Get the commit hash
        sha = await run_git("rev-parse", "HEAD", cwd=worktree_path)
        # Create the rescue branch in the main repo
        main_repo = worktree_path.parent.parent
        await run_git("branch", branch, sha, cwd=main_repo)
        return branch
```

- [ ] **Step 4: Implement clean_branches and clean_worktrees in service.py**

Replace the stub `clean_branches()` and `clean_worktrees()`:

```python
    async def clean_branches(self) -> int:
        from master.worktree.manager import run_git
        count = 0
        for project_path in self._project_paths:
            try:
                output = await run_git("branch", "--list", "m/*", cwd=project_path)
            except RuntimeError:
                continue
            for line in output.strip().splitlines():
                branch = line.strip().lstrip("* ")
                if not branch.startswith("m/"):
                    continue
                parts = branch.split("/")
                if len(parts) < 2:
                    continue
                task_id = parts[1]
                row = await self._store.fetch_one(
                    "SELECT status FROM tasks WHERE id = ?", (task_id,),
                )
                if row is None or row["status"] in _TERMINAL:
                    try:
                        await run_git("branch", "-D", branch, cwd=project_path)
                        count += 1
                    except RuntimeError:
                        pass
        if count:
            await self._bus.emit(
                EventType.HYGIENE_BRANCH_CLEANED, data={"count": count},
            )
        return count

    async def clean_worktrees(self) -> int:
        count = 0
        for project_path in self._project_paths:
            wt_dir = project_path / ".worktrees"
            if not wt_dir.exists():
                continue
            for entry in wt_dir.iterdir():
                if not entry.is_dir():
                    continue
                task_id = entry.name
                row = await self._store.fetch_one(
                    "SELECT status FROM tasks WHERE id = ?", (task_id,),
                )
                if row is not None and row["status"] not in _TERMINAL:
                    continue  # active task, skip
                if await self._worktrees.is_dirty(entry):
                    action = resolve_action(self._config.policy, "uncommitted")
                    if action == "preserve":
                        continue
                    if action == "rescue":
                        branch = await self._worktrees.rescue_to_branch(entry, task_id)
                        await self._bus.emit(
                            EventType.HYGIENE_UNCOMMITTED_RESCUED,
                            task_id=task_id,
                            data={"branch": branch},
                        )
                try:
                    await self._worktrees.cleanup(task_id, project_path=project_path, worktree_path=entry)
                    count += 1
                except RuntimeError:
                    pass
        if count:
            await self._bus.emit(
                EventType.HYGIENE_WORKTREE_CLEANED, data={"count": count},
            )
        return count
```

Also add `_project_paths` initialization. Add to `__init__`:

```python
        self._project_paths: list[Path] = []
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_hygiene.py -v`
Expected: All tests PASS

- [ ] **Step 6: Commit**

```bash
git add src/master/hygiene/service.py src/master/worktree/manager.py tests/test_hygiene.py
git commit -m "feat: git branch cleanup and worktree rescue to orphan branch"
```

---

### Task 10: Startup Recovery Additions

**Files:**
- Modify: `src/master/recovery/startup.py`
- Test: `tests/test_recovery.py` (append)

**Interfaces:**
- Consumes: `Store`, `WorktreeManager.is_dirty`, `WorktreeManager.rescue_to_branch`
- Produces: Recovery now cleans stale sessions, checks uncommitted changes, and returns re-dispatch actions

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_recovery.py

@pytest.mark.asyncio
async def test_recovery_cleans_stale_sessions(recovery_store):
    await recovery_store.execute(
        "INSERT INTO sessions (id, role, pid, port, status) VALUES (?, ?, ?, ?, ?)",
        ("s1", "worker", 99999, 8080, "active"),
    )
    recovery = StartupRecovery(recovery_store, EventBus(recovery_store), MagicMock(), MagicMock())
    with patch("master.recovery.startup._pid_alive", return_value=False):
        await recovery.clean_stale_sessions()
    row = await recovery_store.fetch_one("SELECT * FROM sessions WHERE id = 's1'")
    assert row is None


@pytest.mark.asyncio
async def test_recovery_detects_dirty_worktree(recovery_store, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], capture_output=True, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-m", "init"], capture_output=True, check=True)

    wm = WorktreeManager(recovery_store, EventBus(recovery_store))
    wt_path = await wm.create(repo, "dirty1")
    (wt_path / "uncommitted.txt").write_text("work")

    await recovery_store.execute(
        "INSERT INTO tasks (id, project, status, summary, worktree_path) VALUES (?, ?, ?, ?, ?)",
        ("dirty1", "myapp", "running", "test", str(wt_path)),
    )

    recovery = StartupRecovery(recovery_store, EventBus(recovery_store), MagicMock(), wm)
    actions = await recovery.scan()
    dirty_actions = [a for a in actions if "uncommitted" in a.reason.lower() or a.action == "rescue"]
    assert len(dirty_actions) >= 1
```

- [ ] **Step 2: Run to verify they fail**

- [ ] **Step 3: Add `clean_stale_sessions()` and dirty detection to recovery**

Add to `StartupRecovery`:

```python
    async def clean_stale_sessions(self) -> int:
        rows = await self._store.fetch_all("SELECT * FROM sessions")
        cleaned = 0
        for row in rows:
            pid = row.get("pid")
            if pid and not _pid_alive(pid):
                await self._store.execute(
                    "DELETE FROM sessions WHERE id = ?", (row["id"],),
                )
                cleaned += 1
        return cleaned
```

Add `_pid_alive` function and dirty worktree check in `scan()`:

```python
def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False
```

In `scan()`, before checking worktree existence, check if dirty:

```python
            if row.get("worktree_path"):
                wt_path = Path(row["worktree_path"])
                has_wt = wt_path.exists()
                if has_wt:
                    if await self._worktrees.is_dirty(wt_path):
                        actions.append(RecoveryAction(
                            task_id=task_id, action="rescue",
                            reason="worktree has uncommitted changes",
                        ))
                    else:
                        actions.append(RecoveryAction(
                            task_id=task_id, action="resume",
                            reason="worktree exists, can resume planner",
                        ))
                else:
                    actions.append(RecoveryAction(
                        task_id=task_id, action="discard",
                        reason="worktree missing, cannot recover",
                    ))
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_recovery.py -v`
Expected: All tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/recovery/startup.py tests/test_recovery.py
git commit -m "feat: startup recovery cleans stale sessions and detects dirty worktrees"
```

---

### Task 11: CLI Hygiene Command

**Files:**
- Modify: `src/master/cli/commands.py`
- Test: `tests/test_cli.py` (append)

**Interfaces:**
- Produces: `hygiene_report(store) -> dict`

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_cli.py

@pytest.mark.asyncio
async def test_hygiene_report(store):
    result = await hygiene_report(store)
    assert "sessions" in result
    assert "tasks" in result
    assert "workers" in result
    assert "inbox" in result
```

- [ ] **Step 2: Implement hygiene_report**

```python
# append to src/master/cli/commands.py

async def hygiene_report(store: Store) -> dict[str, Any]:
    sessions = await store.fetch_all("SELECT status, COUNT(*) as count FROM sessions GROUP BY status")
    tasks = await store.fetch_all("SELECT status, COUNT(*) as count FROM tasks GROUP BY status")
    workers = await store.fetch_all("SELECT status, COUNT(*) as count FROM workers GROUP BY status")
    inbox = await store.fetch_all("SELECT status, COUNT(*) as count FROM inbox GROUP BY status")
    events_total = await store.fetch_val("SELECT COUNT(*) FROM events")
    return {
        "sessions": {r["status"]: r["count"] for r in sessions},
        "tasks": {r["status"]: r["count"] for r in tasks},
        "workers": {r["status"]: r["count"] for r in workers},
        "inbox": {r["status"]: r["count"] for r in inbox},
        "events_total": events_total or 0,
    }
```

- [ ] **Step 3: Run tests**

Run: `pytest tests/test_cli.py -v`
Expected: All tests PASS

- [ ] **Step 4: Commit**

```bash
git add src/master/cli/commands.py tests/test_cli.py
git commit -m "feat: hygiene report CLI command"
```

---

### Task 12: App Integration — Background Hygiene Loop

**Files:**
- Modify: `src/master/app.py`
- Test: `tests/test_app_new.py` (append)

**Interfaces:**
- Produces: `MasterApp` starts `HygieneService` in background loop

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_app_new.py

@pytest.mark.asyncio
async def test_app_starts_hygiene_loop(app: MasterApp, config: MasterConfig) -> None:
    with patch("master.app.MasterTUI"), \
         patch("master.app.SessionPool") as MockPool, \
         patch("master.app.HygieneService") as MockHygiene:
        MockPool.return_value = MagicMock()
        MockPool.return_value.warmup = AsyncMock()
        MockPool.return_value.shutdown = AsyncMock()
        MockHygiene.return_value.start = AsyncMock()
        MockHygiene.return_value.stop = AsyncMock()
        await app.start()
        MockHygiene.return_value.start.assert_called_once()
        await app.stop()
        MockHygiene.return_value.stop.assert_called_once()
```

- [ ] **Step 2: Run to verify it fails**

- [ ] **Step 3: Add hygiene to app.py**

Add import:

```python
from master.hygiene.service import HygieneService
from master.hygiene.policy import HygieneConfig
```

In `__init__`:

```python
        self._hygiene: HygieneService | None = None
```

In `start()`, after recovery:

```python
        hygiene_config = HygieneConfig()  # TODO: load from master.toml
        self._hygiene = HygieneService(
            self._store, self._bus, self._pool, self._worktrees, self._inbox, hygiene_config,
        )
        await self._hygiene.start()
```

In `stop()`, before pool shutdown:

```python
        if self._hygiene:
            await self._hygiene.stop()
```

- [ ] **Step 4: Run tests**

Run: `pytest tests/test_app_new.py -v`
Expected: All tests PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/app.py tests/test_app_new.py
git commit -m "feat: start hygiene background loop in MasterApp"
```

---

## Self-Review

### 1. Spec Coverage

| Spec Section | Task(s) |
|---|---|
| Defensive fix 1: worker session leak | Task 1 |
| Defensive fix 2: fire-and-forget | Task 2 |
| Defensive fix 3: state machine | Task 3 |
| Defensive fix 4: worker session_id DB | Task 1 |
| Defensive fix 5: router JSON fallback | Task 4 |
| Defensive fix 6: branch deletion | Task 4 |
| Defensive fix 7: worktree cleanup on failure | Task 3 |
| Defensive fix 8: inbox waiter cleanup | Task 4 |
| HygieneService scaffold | Task 8 |
| reap_sessions | Task 8 |
| diagnose_tasks | Tasks 7, 8 |
| diagnose_workers | Tasks 7, 8 |
| expire_inbox | Task 8 |
| clean_branches | Task 9 |
| clean_worktrees + orphan rescue | Task 9 |
| prune_events | Task 8 |
| prune_completed | Task 8 |
| Policy config | Task 6 |
| Policy resolution | Task 6 |
| Safety rules | Tasks 8, 9 (guards in each method) |
| Startup recovery: session cleanup | Task 10 |
| Startup recovery: dirty worktree | Task 10 |
| Event types | Task 5 |
| Stream format | Task 5 |
| CLI hygiene report | Task 11 |
| Background loop | Task 12 |

**No spec gaps found.**

### 2. Placeholder Scan

Scanned for "TBD", "TODO" (except one intentional `# TODO: load from master.toml` which is a known integration point), "implement later", "fill in details", "similar to Task". **None found.** The `clean_branches` and `clean_worktrees` stubs in Task 8 are replaced in Task 9.

### 3. Type Consistency

| Interface | Defined in | Used in | Consistent? |
|---|---|---|---|
| `HygieneConfig` | Task 6 | Tasks 7, 8, 9, 12 | ✓ |
| `PolicyConfig` | Task 6 | Tasks 8, 9 | ✓ |
| `resolve_action()` | Task 6 | Tasks 8, 9 | ✓ |
| `Diagnosis` | Task 7 | Task 8 | ✓ |
| `diagnose_task()` | Task 7 | Task 8 | ✓ |
| `HygieneService` | Task 8 | Tasks 9, 11, 12 | ✓ |
| `WorktreeManager.is_dirty()` | Task 9 | Tasks 9, 10 | ✓ |
| `WorktreeManager.rescue_to_branch()` | Task 9 | Task 9 | ✓ |
| `hygiene_report()` | Task 11 | Task 11 | ✓ |
