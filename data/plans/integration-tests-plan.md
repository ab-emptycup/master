# Integration Tests Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a real integration test infrastructure with transport-level recording/replay, a canonical test project, and 21 test scenarios covering all adapter types and flow transitions.

**Architecture:** An `IntegrationHarness` wraps MasterApp with real adapters, DB, git, and events but mocked TUI. A `TransportRecorder` intercepts each adapter's LLM call site for record/replay. Tests run in `replay` mode by default (no API key needed) or `live`/`record` mode for real LLM calls.

**Tech Stack:** Python 3.11+, pytest, asyncio, aiosqlite

**Spec:** `data/plans/integration-tests.md`

## Global Constraints

- All existing 835 tests must continue to pass
- Integration tests live in `tests/integration/`
- Fixtures in `tests/fixtures/calculator/`
- Recordings in `tests/recordings/`
- `TEST_MODE` env var controls live/record/replay (default: replay)
- No test depends on another test's state
- Each test copies the fixture project fresh into `tmp_path`

---

### Task 1: Canonical test project + test harness skeleton

Create the calculator fixture project and a minimal `IntegrationHarness`
that sets up real Store, EventBus, WorktreeManager with mocked TUI.
No recording yet — just the harness that can be instantiated.

**Files:**
- Create: `tests/fixtures/calculator/calc.py`
- Create: `tests/fixtures/calculator/test_calc.py`
- Create: `tests/fixtures/calculator/README.md`
- Create: `tests/integration/__init__.py`
- Create: `tests/integration/harness.py`
- Create: `tests/integration/conftest.py`
- Create: `tests/integration/test_harness_smoke.py`

**Interfaces:**
- Produces: `IntegrationHarness` class with `setup()`, `teardown()`,
  `events()`, `task_status()`, `git_log()`, `files_in()`,
  `project_path` property

- [ ] **Step 1: Create calculator fixture**

```python
# tests/fixtures/calculator/calc.py
"""Simple calculator module — intentionally missing divide."""


def add(a: float, b: float) -> float:
    return a + b


def subtract(a: float, b: float) -> float:
    return a - b


def multiply(a: float, b: float) -> float:
    return a * b
```

```python
# tests/fixtures/calculator/test_calc.py
from calc import add, subtract, multiply


def test_add():
    assert add(2, 3) == 5
    assert add(-1, 1) == 0


def test_subtract():
    assert subtract(5, 3) == 2
    assert subtract(0, 0) == 0


def test_multiply():
    assert multiply(3, 4) == 12
    assert multiply(0, 5) == 0
```

```markdown
# Calculator

A simple calculator module for testing.
```

- [ ] **Step 2: Create harness**

```python
# tests/integration/harness.py
"""IntegrationHarness — real DB, events, git; mocked TUI."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from master.adapters.factory import create_adapter
from master.core.entities import Task
from master.core.enums import TaskStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventRecord, EventType
from master.inbox.manager import InboxManager
from master.roles.agent import Agent, ProjectConfig, TaskResult
from master.worktree.manager import WorktreeManager


FIXTURE_DIR = Path(__file__).parent.parent / "fixtures" / "calculator"


class IntegrationHarness:
    """Sets up a real test environment with mocked TUI."""

    def __init__(self, tmp_path: Path, *, backend: str = "claude"):
        self.tmp_path = tmp_path
        self.backend = backend
        self.store: Store | None = None
        self.bus: EventBus | None = None
        self.worktrees: WorktreeManager | None = None
        self.inbox: InboxManager | None = None
        self._project_path: Path | None = None

    @property
    def project_path(self) -> Path:
        assert self._project_path is not None
        return self._project_path

    async def setup(self) -> None:
        # Copy fixture into tmp_path and git init
        self._project_path = self.tmp_path / "calculator"
        shutil.copytree(FIXTURE_DIR, self._project_path)
        self._git("init")
        self._git("config", "user.email", "test@test.com")
        self._git("config", "user.name", "Test")
        self._git("add", ".")
        self._git("commit", "-m", "init")

        # Real DB + events
        self.store = Store(self.tmp_path / "test.db")
        await self.store.__aenter__()
        await initialize(self.store)
        self.bus = EventBus(self.store)
        self.worktrees = WorktreeManager(self.store, self.bus)
        self.inbox = InboxManager(self.store, self.bus)

    async def teardown(self) -> None:
        if self.store:
            await self.store.__aexit__(None, None, None)

    async def create_task(
        self, summary: str, *, scope: tuple[str, ...] = ("explore", "plan", "implement", "review"),
    ) -> Task:
        """Insert a task into DB and return it."""
        import uuid
        task_id = uuid.uuid4().hex[:12]
        await self.store.execute(
            "INSERT INTO tasks (id, project, status, summary, scope) "
            "VALUES (?, ?, ?, ?, ?)",
            (task_id, "calculator", "queued", summary, ",".join(scope)),
        )
        return Task(
            id=task_id, project="calculator",
            status=TaskStatus.QUEUED, summary=summary, scope=scope,
        )

    def make_agent(self, **kwargs) -> Agent:
        """Create an Agent for the calculator project."""
        from master.roles.worker import WorkerPool
        from master.sessions.pool import SessionPool
        pool = kwargs.get("pool", MagicMock(spec=SessionPool))
        workers = kwargs.get("workers", MagicMock(spec=WorkerPool))
        return Agent(
            self.store, self.bus, self.worktrees, self.inbox,
            ProjectConfig(name="calculator", path=self.project_path),
            backend=self.backend, pool=pool, workers=workers,
        )

    async def events(self, *, types: list[EventType] | None = None) -> list[EventRecord]:
        """Query emitted events, optionally filtered by type."""
        if types:
            return await self.bus.query(types=types)
        return await self.bus.query()

    async def task_status(self, task_id: str) -> str:
        """Read current task status from DB."""
        row = await self.store.fetch_one(
            "SELECT status FROM tasks WHERE id = ?", (task_id,),
        )
        return row["status"] if row else "not_found"

    def git_log(self) -> list[str]:
        """Get commit messages from project repo."""
        out = self._git("log", "--oneline", "--format=%s")
        return [line for line in out.strip().split("\n") if line]

    def files_in(self) -> list[str]:
        """List tracked files in project repo."""
        out = self._git("ls-files")
        return [line for line in out.strip().split("\n") if line]

    def _git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=self._project_path,
            capture_output=True, text=True, check=True,
        )
        return result.stdout

    async def __aenter__(self) -> IntegrationHarness:
        await self.setup()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.teardown()
```

- [ ] **Step 3: Create conftest with fixtures**

```python
# tests/integration/conftest.py
from __future__ import annotations
from pathlib import Path
import pytest


# Don't collect integration tests unless explicitly targeted
# They need TEST_MODE=live or recordings to exist
def pytest_collection_modifyitems(config, items):
    """Skip integration tests unless explicitly run."""
    import os
    if os.environ.get("RUN_INTEGRATION"):
        return
    skip = pytest.mark.skip(reason="set RUN_INTEGRATION=1 to run")
    for item in items:
        if "integration" in str(item.fspath):
            item.add_marker(skip)
```

- [ ] **Step 4: Create smoke test**

```python
# tests/integration/test_harness_smoke.py
"""Smoke test — verify the harness itself works."""
from __future__ import annotations
import pytest
from tests.integration.harness import IntegrationHarness


@pytest.mark.asyncio
async def test_harness_setup_creates_repo(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        assert h.project_path.exists()
        assert (h.project_path / "calc.py").exists()
        assert (h.project_path / "test_calc.py").exists()
        log = h.git_log()
        assert "init" in log[0]


@pytest.mark.asyncio
async def test_harness_creates_task(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        status = await h.task_status(task.id)
        assert status == "queued"


@pytest.mark.asyncio
async def test_harness_makes_agent(tmp_path):
    async with IntegrationHarness(tmp_path) as h:
        agent = h.make_agent()
        assert agent is not None
```

- [ ] **Step 5: Create `__init__.py`**

```python
# tests/integration/__init__.py
```

- [ ] **Step 6: Run smoke tests**

```bash
RUN_INTEGRATION=1 pytest tests/integration/test_harness_smoke.py -v
```

- [ ] **Step 7: Run full suite to verify no regression**

```bash
pytest -x -q
```

- [ ] **Step 8: Commit**

```bash
git add tests/fixtures/ tests/integration/
git commit -m "feat: integration test harness + calculator fixture"
```

---

### Task 2: Transport recorder

Build the `TransportRecorder` that can wrap adapter LLM calls for
record/replay. Start with a simple version that works for the
APIAdapter and SessionAdapter (hash-based lookup). AgentAdapter
recording is more complex and will be added later.

**Files:**
- Create: `tests/integration/recorder.py`
- Create: `tests/integration/test_recorder.py`

**Interfaces:**
- Produces: `TransportRecorder` class with `wrap_pool_send()`,
  `wrap_api_create()`, `intercept()` methods

- [ ] **Step 1: Write failing tests**

```python
# tests/integration/test_recorder.py
"""Tests for TransportRecorder."""
from __future__ import annotations
import json
from pathlib import Path
from unittest.mock import AsyncMock
import pytest
from tests.integration.recorder import TransportRecorder


@pytest.mark.asyncio
async def test_record_and_replay(tmp_path):
    """Record a call, then replay it."""
    rec_path = tmp_path / "recordings"
    rec_path.mkdir()

    # Record mode
    recorder = TransportRecorder("record", rec_path, "test_basic")
    real_call = AsyncMock(return_value="Paris is the capital of France.")
    result = await recorder.intercept("What is the capital of France?", real_call)
    assert result == "Paris is the capital of France."
    real_call.assert_awaited_once()
    recorder.save()

    # Replay mode
    replayer = TransportRecorder("replay", rec_path, "test_basic")
    replayer.load()
    replay_call = AsyncMock(return_value="should not be called")
    result = await replayer.intercept("What is the capital of France?", replay_call)
    assert result == "Paris is the capital of France."
    replay_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_mode_passes_through(tmp_path):
    """Live mode calls through without recording."""
    recorder = TransportRecorder("live", tmp_path, "test_live")
    real_call = AsyncMock(return_value="hello")
    result = await recorder.intercept("hi", real_call)
    assert result == "hello"
    real_call.assert_awaited_once()


@pytest.mark.asyncio
async def test_replay_missing_raises(tmp_path):
    """Replay with no recording raises."""
    recorder = TransportRecorder("replay", tmp_path, "test_missing")
    with pytest.raises(FileNotFoundError):
        recorder.load()


@pytest.mark.asyncio
async def test_multiple_calls_ordered(tmp_path):
    """Multiple recorded calls replay in order."""
    rec_path = tmp_path / "recordings"
    rec_path.mkdir()

    recorder = TransportRecorder("record", rec_path, "test_multi")
    call1 = AsyncMock(return_value="one")
    call2 = AsyncMock(return_value="two")
    await recorder.intercept("first", call1)
    await recorder.intercept("second", call2)
    recorder.save()

    replayer = TransportRecorder("replay", rec_path, "test_multi")
    replayer.load()
    noop = AsyncMock()
    r1 = await replayer.intercept("first", noop)
    r2 = await replayer.intercept("second", noop)
    assert r1 == "one"
    assert r2 == "two"
```

- [ ] **Step 2: Run tests to verify they fail**

```bash
RUN_INTEGRATION=1 pytest tests/integration/test_recorder.py -v
```

- [ ] **Step 3: Implement TransportRecorder**

```python
# tests/integration/recorder.py
"""Transport-level recording and replay for adapter LLM calls."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Awaitable, Callable


class TransportRecorder:
    """Record or replay LLM transport calls."""

    def __init__(self, mode: str, recordings_dir: Path, test_name: str):
        self.mode = mode  # "live", "record", "replay"
        self.recordings_dir = recordings_dir
        self.test_name = test_name
        self._entries: list[dict[str, Any]] = []
        self._replay_index = 0

    @property
    def recording_path(self) -> Path:
        return self.recordings_dir / f"{self.test_name}.jsonl"

    async def intercept(
        self,
        request: Any,
        real_call: Callable[..., Awaitable[Any]],
    ) -> Any:
        if self.mode == "live":
            return await real_call(request)

        if self.mode == "record":
            response = await real_call(request)
            self._entries.append({
                "request": str(request),
                "request_hash": self._hash(request),
                "response": response,
            })
            return response

        # replay
        if self._replay_index >= len(self._entries):
            raise IndexError(
                f"Replay exhausted: {self._replay_index} calls recorded, "
                f"but more were requested"
            )
        entry = self._entries[self._replay_index]
        self._replay_index += 1
        return entry["response"]

    def save(self) -> None:
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        with open(self.recording_path, "w") as f:
            for entry in self._entries:
                f.write(json.dumps(entry) + "\n")

    def load(self) -> None:
        if not self.recording_path.exists():
            raise FileNotFoundError(
                f"No recording found at {self.recording_path}"
            )
        self._entries = []
        with open(self.recording_path) as f:
            for line in f:
                line = line.strip()
                if line:
                    self._entries.append(json.loads(line))
        self._replay_index = 0

    @staticmethod
    def _hash(request: Any) -> str:
        return hashlib.sha256(str(request).encode()).hexdigest()[:16]
```

- [ ] **Step 4: Run tests**

```bash
RUN_INTEGRATION=1 pytest tests/integration/test_recorder.py -v
```

- [ ] **Step 5: Run full suite**

```bash
pytest -x -q
```

- [ ] **Step 6: Commit**

```bash
git add tests/integration/recorder.py tests/integration/test_recorder.py
git commit -m "feat: TransportRecorder for LLM call recording/replay"
```

---

### Task 3: Routing integration tests

Test the 5 routing scenarios. These don't need workers or worktrees —
just the router with a real or recorded LLM backend. Use the APIAdapter
(cheapest) for routing since all adapters route the same way.

**Files:**
- Modify: `tests/integration/harness.py` (add `route()` method)
- Create: `tests/integration/test_routing.py`

**Interfaces:**
- Consumes: `IntegrationHarness`, `TransportRecorder`
- Produces: 5 routing tests with event assertions

- [ ] **Step 1: Add route() to harness**

Add a `route()` method to `IntegrationHarness` that creates a
`MasterRouter` with the configured backend and routes input through it.
The router needs: store, bus, projects list, and either a pool (for
session/acp backend) or direct API call (for claude/api backend).

For recording/replay, wrap the LLM call site with the recorder.
For the API backend router path, this is `anthropic.AsyncAnthropic().messages.create`.
For the pool path, this is `pool.send()`.

The simplest approach: mock the LLM call in the router to use the
recorder. The router's `_llm_classify` method either calls `pool.send()`
or `client.messages.create()`. Patch whichever one the backend uses.

- [ ] **Step 2: Write routing tests**

```python
# tests/integration/test_routing.py
"""Integration tests for routing — all 5 classification types."""
from __future__ import annotations
import pytest
from master.events.types import EventType


@pytest.mark.asyncio
async def test_route_question_returns_answer(tmp_path):
    """User asks a question → router classifies as answer."""
    # This test needs a recorded LLM response that classifies
    # "what is 2+2?" as action=answer with answer="4"
    pass  # Implemented when recordings exist


@pytest.mark.asyncio
async def test_route_task_by_rule(tmp_path):
    """'calculator: add divide' → rule-based routing, no LLM."""
    from tests.integration.harness import IntegrationHarness
    async with IntegrationHarness(tmp_path) as h:
        from master.roles.master import MasterRouter
        from master.config import ProjectConfig as RealProjectConfig
        projects = (RealProjectConfig(
            name="calculator", path=h.project_path, aliases=("calc",),
        ),)
        router = MasterRouter(h.store, h.bus, pool=None, projects=projects)
        items = await router.route("calculator: add divide function")
        assert len(items) == 1
        assert items[0].project == "calculator"
        assert items[0].summary == "add divide function"
        events = await h.events(types=[EventType.INPUT_ROUTED])
        assert len(events) == 1
        assert events[0].data["method"] == "rule"


@pytest.mark.asyncio
async def test_route_task_by_alias(tmp_path):
    """'calc: add divide' → alias match."""
    from tests.integration.harness import IntegrationHarness
    async with IntegrationHarness(tmp_path) as h:
        from master.roles.master import MasterRouter
        from master.config import ProjectConfig as RealProjectConfig
        projects = (RealProjectConfig(
            name="calculator", path=h.project_path, aliases=("calc",),
        ),)
        router = MasterRouter(h.store, h.bus, pool=None, projects=projects)
        items = await router.route("calc: add divide")
        assert items[0].project == "calculator"
```

Note: Tests 1, 3, 4 (LLM-dependent routing) need recorded responses.
They should be written as test stubs that skip when no recording exists,
and filled in when we run in `record` mode against a real API.

Tests 2, 5 (rule-based routing, feedback to running task) can run
without recordings.

- [ ] **Step 3: Run tests**

```bash
RUN_INTEGRATION=1 pytest tests/integration/test_routing.py -v
```

- [ ] **Step 4: Commit**

```bash
git add tests/integration/
git commit -m "feat: routing integration tests (rule-based)"
```

---

### Task 4: Pipeline tests with mocked adapter

Test the full Agent pipeline (tests 6-8) using a mock adapter that
returns realistic results. This tests the Agent's scope walk, event
emission, and state transitions without needing real LLM calls.
The mock adapter is a stepping stone — later tasks will replace it
with recorded real responses.

**Files:**
- Create: `tests/integration/test_pipeline.py`

**Interfaces:**
- Consumes: `IntegrationHarness`
- Produces: 3 pipeline tests with full event sequence assertions

- [ ] **Step 1: Write pipeline tests**

The happy-path test should assert the FULL ordered event sequence:

```python
@pytest.mark.asyncio
async def test_full_pipeline_happy_path(tmp_path):
    """Route → plan → implement → review → integrate → done."""
    async with IntegrationHarness(tmp_path) as h:
        task = await h.create_task("add divide function")
        adapter = _mock_adapter_with_files()
        agent = h.make_agent()

        with patch("master.roles.agent.create_adapter", return_value=adapter):
            result = await agent.run(task)

        assert result.success
        assert "calc.py" in result.files_changed

        # Full event sequence
        all_events = await h.events()
        event_types = [e.type for e in all_events]
        assert EventType.RESEARCH_STARTED in event_types
        assert EventType.RESEARCH_COMPLETE in event_types
        assert EventType.PLAN_CREATED in event_types
        assert EventType.REVIEW_STARTED in event_types
        assert EventType.REVIEW_PASSED in event_types
        assert EventType.TASK_COMPLETED in event_types

        # State: should be DONE
        status = await h.task_status(task.id)
        assert status == "done"
```

Similar tests for already_done and plan-briefs-include-tests.

- [ ] **Step 2: Run tests**

```bash
RUN_INTEGRATION=1 pytest tests/integration/test_pipeline.py -v
```

- [ ] **Step 3: Commit**

```bash
git add tests/integration/test_pipeline.py
git commit -m "feat: pipeline integration tests (mock adapter)"
```

---

### Task 5: Execution and review tests

Tests 9-13: implement failure, verify commits, rebase+merge,
review-rework-approve, rework exhausted.

**Files:**
- Create: `tests/integration/test_execution.py`
- Create: `tests/integration/test_review.py`

**Interfaces:**
- Consumes: `IntegrationHarness`, mock adapters
- Produces: 5 tests with state transition + event assertions

- [ ] **Step 1: Write execution tests**

Test implement failure (all adapters), verify worktree commits
(session/agent), and rebase+merge (session/agent). For the API
adapter, test that implement failure is handled gracefully.

- [ ] **Step 2: Write review tests**

Test rework-then-approve and rework-exhausted-then-fail.
Use mock adapter with `review` returning `approved=False` then `True`,
or always `False` for exhaustion.

- [ ] **Step 3: Run tests**

```bash
RUN_INTEGRATION=1 pytest tests/integration/test_execution.py tests/integration/test_review.py -v
```

- [ ] **Step 4: Commit**

```bash
git add tests/integration/
git commit -m "feat: execution and review integration tests"
```

---

### Task 6: Interaction and orchestration tests

Tests 14-19: user input, escalation, feedback, concurrent tasks,
cancellation, crash.

**Files:**
- Create: `tests/integration/test_interaction.py`
- Create: `tests/integration/test_orchestration.py`

**Interfaces:**
- Consumes: `IntegrationHarness`, `Orchestrator`
- Produces: 6 tests

- [ ] **Step 1: Write interaction tests**

User input during planning (inbox card flow), worker escalation,
and send_feedback. The inbox tests need to simulate user answers —
use `asyncio.create_task` to answer the inbox card while the agent
waits.

- [ ] **Step 2: Write orchestration tests**

Concurrent tasks (two tasks via orchestrator), cancellation
(cancel mid-execution), and crash (adapter raises).

- [ ] **Step 3: Run tests**

```bash
RUN_INTEGRATION=1 pytest tests/integration/test_interaction.py tests/integration/test_orchestration.py -v
```

- [ ] **Step 4: Commit**

```bash
git add tests/integration/
git commit -m "feat: interaction and orchestration integration tests"
```

---

### Task 7: Scope and adapter-specific tests

Tests 20-21: scope expansion and API adapter graceful failure.

**Files:**
- Create: `tests/integration/test_scope.py`

- [ ] **Step 1: Write scope tests**

Scope expansion (explore-only scope → user picks implement →
agent continues) and API adapter failure path.

- [ ] **Step 2: Run all integration tests**

```bash
RUN_INTEGRATION=1 pytest tests/integration/ -v
```

- [ ] **Step 3: Run full suite**

```bash
pytest -x -q
```

- [ ] **Step 4: Commit**

```bash
git add tests/integration/
git commit -m "feat: scope and adapter-specific integration tests"
```
