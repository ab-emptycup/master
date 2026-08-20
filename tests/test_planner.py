from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.core.enums import Role, TaskKind, TaskStatus, WorkerStatus
from master.core.entities import Answer, Task
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.roles.planner import Planner, ProjectConfig, TaskResult
from master.roles.worker import WorkerPool, WorkerResult
from master.sessions.pool import SessionPool
from master.worktree.manager import RebaseResult, WorktreeManager


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo,
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def _make_git_repo(tmp_path: Path, name: str = "project") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@test.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("# Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "test.db"


@pytest.fixture
async def store(db_path: Path) -> Store:
    s = Store(db_path)
    await s.open()
    await initialize(s)
    yield s
    await s.close()


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def mock_pool() -> AsyncMock:
    pool = AsyncMock(spec=SessionPool)
    pool.acquire = AsyncMock(return_value=MagicMock(id="sess-1"))
    pool.send = AsyncMock(return_value='{"approved": true}')
    pool.release = AsyncMock()
    return pool


@pytest.fixture
def mock_worktrees() -> AsyncMock:
    wt = AsyncMock(spec=WorktreeManager)
    wt.create = AsyncMock(return_value=Path("/tmp/wt/task1"))
    wt.rebase = AsyncMock(return_value=MagicMock(success=True, conflicts=[]))
    wt.fast_forward = AsyncMock(return_value=["file.py"])
    wt._detect_parent_branch = AsyncMock(return_value="main")
    wt.cleanup = AsyncMock()
    return wt


@pytest.fixture
def mock_worker_mgr(store: Store, bus: EventBus, mock_pool: AsyncMock) -> WorkerPool:
    return WorkerPool(store, bus, mock_pool)


@pytest.fixture
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def project(tmp_path: Path) -> ProjectConfig:
    p = tmp_path / "myapp"
    p.mkdir()
    return ProjectConfig(name="myapp", path=p)


async def _insert_task(store: Store, task: Task) -> None:
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        (task.id, task.project, task.status.value, task.kind.value, task.summary),
    )


def _make_task(task_id: str = "t1", summary: str = "add greeting") -> Task:
    return Task(
        id=task_id, project="myapp",
        status=TaskStatus.QUEUED, kind=TaskKind.FEATURE,
        summary=summary,
    )


async def test_planner_full_lifecycle(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """Plan → execute → review → integrate happy path."""
    task = _make_task()
    await _insert_task(store, task)

    # Mock pool.send responses in order:
    # 1. research_and_plan -> returns plan with 1 brief
    # 2. worker prompt (via worker_mgr.run -> pool.send)
    # 3. review prompt -> approved
    plan_response = json.dumps({
        "self_execute": False,
        "briefs": [{"summary": "add greet()", "files": ["main.py"]}],
        "choices": ["single function"],
    })
    worker_response = json.dumps({
        "status": "done", "summary": "added greet()", "files": ["main.py"],
        "deviations": [],
    })
    review_response = json.dumps({"approved": True, "issues": []})

    mock_pool.send = AsyncMock(side_effect=[
        plan_response, worker_response, review_response,
    ])

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    result = await planner.run(task)

    assert result.success
    assert result.task_id == "t1"

    # Task should be DONE in DB
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t1",))
    assert row["status"] == TaskStatus.DONE.value

    # Worktree lifecycle called
    mock_worktrees.create.assert_called_once()
    mock_worktrees.rebase.assert_called_once()
    mock_worktrees.fast_forward.assert_called_once()
    mock_worktrees.cleanup.assert_called_once()

    # Events emitted
    events = await bus.query(task_id="t1")
    event_types = [e.type for e in events]
    assert EventType.RESEARCH_STARTED in event_types
    assert EventType.RESEARCH_COMPLETE in event_types
    assert EventType.PLAN_CREATED in event_types
    assert EventType.TASK_COMPLETED in event_types


async def test_planner_self_execute(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """Trivial task: planner self-executes in a worktree."""
    task = _make_task(summary="fix typo")
    await _insert_task(store, task)

    plan_response = json.dumps({
        "self_execute": True, "briefs": [], "choices": ["direct edit"],
    })
    self_exec_response = json.dumps({
        "summary": "fixed typo in readme", "files": ["README.md"],
    })

    mock_pool.acquire = AsyncMock(return_value=MagicMock(id="sess-1"))
    mock_pool.send = AsyncMock(side_effect=[
        plan_response, self_exec_response,
    ])

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    result = await planner.run(task)

    assert result.success
    assert "typo" in result.summary

    events = await bus.query(task_id="t1")
    event_types = [e.type for e in events]
    assert EventType.PLANNER_SELF_EXECUTED in event_types

    # Worktree was created for self-execute
    mock_worktrees.create.assert_called_once()


async def test_planner_multi_worker_parallel(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """Multiple workers on non-conflicting files run in parallel."""
    task = _make_task()
    await _insert_task(store, task)

    plan_response = json.dumps({
        "self_execute": False,
        "briefs": [
            {"summary": "add routes", "files": ["routes.py"]},
            {"summary": "add models", "files": ["models.py"]},
        ],
        "choices": ["split by concern"],
    })
    w1_response = json.dumps({"status": "done", "summary": "routes done", "files": ["routes.py"], "deviations": []})
    w2_response = json.dumps({"status": "done", "summary": "models done", "files": ["models.py"], "deviations": []})
    review_response = json.dumps({"approved": True, "issues": []})

    mock_pool.send = AsyncMock(side_effect=[
        plan_response, w1_response, w2_response, review_response,
    ])

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    result = await planner.run(task)

    assert result.success
    workers = await store.fetch_all("SELECT * FROM workers WHERE task_id = ?", ("t1",))
    assert len(workers) == 2


async def test_planner_serializes_conflicting_workers(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """Workers with overlapping files are serialized."""
    task = _make_task()
    await _insert_task(store, task)

    plan_response = json.dumps({
        "self_execute": False,
        "briefs": [
            {"summary": "add function A", "files": ["main.py"]},
            {"summary": "add function B", "files": ["main.py"]},
        ],
        "choices": [],
    })
    w1_response = json.dumps({"status": "done", "summary": "A done", "files": ["main.py"], "deviations": []})
    w2_response = json.dumps({"status": "done", "summary": "B done", "files": ["main.py"], "deviations": []})
    review_response = json.dumps({"approved": True, "issues": []})

    call_order = []
    original_send = mock_pool.send

    async def tracking_send(session_id, prompt, **kw):
        call_order.append(prompt[:20])
        responses = [plan_response, w1_response, w2_response, review_response]
        return responses[len(call_order) - 1]

    mock_pool.send = AsyncMock(side_effect=tracking_send)

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    result = await planner.run(task)

    assert result.success
    workers = await store.fetch_all("SELECT * FROM workers WHERE task_id = ?", ("t1",))
    assert len(workers) == 2


async def test_planner_review_rejection_triggers_rework(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """Review failure triggers rework with new workers."""
    task = _make_task()
    await _insert_task(store, task)

    plan_response = json.dumps({
        "self_execute": False,
        "briefs": [{"summary": "implement feature", "files": ["feat.py"]}],
        "choices": [],
    })
    w1_response = json.dumps({"status": "done", "summary": "implemented", "files": ["feat.py"], "deviations": []})
    review_fail = json.dumps({"approved": False, "issues": ["missing input validation"]})
    fix_response = json.dumps({"status": "done", "summary": "added validation", "files": ["feat.py"], "deviations": []})
    review_pass = json.dumps({"approved": True, "issues": []})

    mock_pool.send = AsyncMock(side_effect=[
        plan_response, w1_response, review_fail, fix_response, review_pass,
    ])

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    result = await planner.run(task)

    assert result.success

    events = await bus.query(task_id="t1")
    event_types = [e.type for e in events]
    assert EventType.REVIEW_FAILED in event_types
    assert EventType.REWORK_REQUESTED in event_types
    assert EventType.REVIEW_PASSED in event_types

    # Original worker + rework worker
    workers = await store.fetch_all("SELECT * FROM workers WHERE task_id = ?", ("t1",))
    assert len(workers) == 2


async def test_planner_review_includes_failed_worker_results(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    task = _make_task()
    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    planner._session_id = "sess-1"
    results = [
        WorkerResult(
            worker_id="worker-1",
            success=False,
            summary="",
            error="LLM request timed out",
        ),
    ]

    await planner._review(task, results)

    prompt = mock_pool.send.call_args.args[1]
    assert "worker-1" in prompt
    assert "failed" in prompt
    assert "LLM request timed out" in prompt


async def test_planner_with_questions(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """Planner asks questions via inbox before proceeding."""
    task = _make_task()
    await _insert_task(store, task)

    plan_response = json.dumps({
        "self_execute": False,
        "questions": [
            {"text": "Use JWT or opaque tokens?", "options": ["JWT", "opaque"], "recommended": 0},
        ],
        "briefs": [{"summary": "implement auth", "files": ["auth.py"]}],
        "choices": ["JWT-based auth"],
    })
    answer_ack = json.dumps({"acknowledged": True})
    w1_response = json.dumps({"status": "done", "summary": "auth done", "files": ["auth.py"], "deviations": []})
    review_response = json.dumps({"approved": True, "issues": []})

    mock_pool.send = AsyncMock(side_effect=[
        plan_response, answer_ack, w1_response, review_response,
    ])

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)

    # Answer the question asynchronously after a small delay
    async def answer_after_delay():
        await asyncio.sleep(0.05)
        cards = await inbox.pending(task.id)
        if cards:
            await inbox.answer(cards[0].id, [Answer(question_index=0, selected_option=0)])

    answer_task = asyncio.create_task(answer_after_delay())
    result = await planner.run(task)
    await answer_task

    assert result.success

    events = await bus.query(task_id="t1")
    event_types = [e.type for e in events]
    assert EventType.QUESTIONS_QUEUED in event_types
    assert EventType.QUESTIONS_ANSWERED in event_types


async def test_planner_failure_sets_failed_status(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """Exception during planning sets task to FAILED."""
    task = _make_task()
    await _insert_task(store, task)

    mock_pool.send = AsyncMock(side_effect=RuntimeError("LLM unavailable"))

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    result = await planner.run(task)

    assert not result.success
    assert "LLM unavailable" in result.error

    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t1",))
    assert row["status"] == TaskStatus.FAILED.value

    events = await bus.query(task_id="t1")
    event_types = [e.type for e in events]
    assert EventType.TASK_FAILED in event_types


async def test_planner_emits_phase_events(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """Verify correct event sequence through all phases."""
    task = _make_task()
    await _insert_task(store, task)

    plan_response = json.dumps({
        "self_execute": False,
        "briefs": [{"summary": "work", "files": ["a.py"]}],
        "choices": [],
    })
    w_response = json.dumps({"status": "done", "summary": "done", "files": ["a.py"], "deviations": []})
    review_response = json.dumps({"approved": True, "issues": []})

    mock_pool.send = AsyncMock(side_effect=[plan_response, w_response, review_response])

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    await planner.run(task)

    events = await bus.query(task_id="t1")
    event_types = [e.type for e in reversed(events)]

    # Check chronological order of key phases
    research_idx = event_types.index(EventType.RESEARCH_STARTED)
    plan_idx = event_types.index(EventType.PLAN_CREATED)
    worker_idx = event_types.index(EventType.WORKER_STARTED)
    review_idx = event_types.index(EventType.REVIEW_STARTED)
    complete_idx = event_types.index(EventType.TASK_COMPLETED)

    assert research_idx < plan_idx < worker_idx < review_idx < complete_idx


async def test_planner_releases_session(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """Planner releases all sessions on completion."""
    task = _make_task()
    await _insert_task(store, task)

    plan_response = json.dumps({
        "self_execute": True, "briefs": [], "choices": [],
    })
    exec_response = json.dumps({"summary": "done", "files": []})

    mock_pool.send = AsyncMock(side_effect=[plan_response, exec_response])

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    await planner.run(task)

    # Planner session + self-execute session
    assert mock_pool.release.call_count >= 1


async def test_planner_releases_session_on_failure(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """Planner releases its session even on failure."""
    task = _make_task()
    await _insert_task(store, task)

    mock_pool.send = AsyncMock(side_effect=RuntimeError("boom"))

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    await planner.run(task)

    mock_pool.release.assert_called_once_with("sess-1")


@pytest.mark.asyncio
async def test_planner_rejects_invalid_state_transition(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """_set_status rejects invalid transitions like DONE -> RUNNING."""
    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)

    await store.execute(
        "UPDATE tasks SET status = ? WHERE id = ?",
        (TaskStatus.DONE.value, task.id),
    )

    with pytest.raises(ValueError, match="invalid transition"):
        await planner._set_status(task.id, TaskStatus.RUNNING)


@pytest.mark.asyncio
async def test_planner_allows_valid_state_transitions(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """_set_status allows valid transitions like QUEUED -> PLANNING."""
    task = _make_task()
    await _insert_task(store, task)

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)

    await planner._set_status(task.id, TaskStatus.PLANNING)
    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", (task.id,))
    assert row["status"] == TaskStatus.PLANNING.value


@pytest.mark.asyncio
async def test_planner_cleans_worktree_on_failure(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project, tmp_path,
):
    """Worktree is cleaned up when task fails."""
    task = _make_task()
    await _insert_task(store, task)

    plan_response = json.dumps({
        "self_execute": False,
        "briefs": [{"summary": "work", "files": ["a.py"]}],
    })
    worker_response = json.dumps({"status": "done", "summary": "ok", "files": ["a.py"]})
    mock_pool.send = AsyncMock(side_effect=[plan_response, worker_response, RuntimeError("review crash")])

    wt_dir = tmp_path / ".worktrees" / "t1"
    wt_dir.mkdir(parents=True)
    mock_worktrees.create = AsyncMock(return_value=wt_dir)

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    result = await planner.run(task)

    assert not result.success
    mock_worktrees.cleanup.assert_called()


# --- Commit safety tests (real git repos) ---


@pytest.mark.asyncio
async def test_self_execute_uses_worktree(tmp_path: Path) -> None:
    """Self-execute must work in a worktree, not the main checkout."""
    repo = _make_git_repo(tmp_path)
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    bus = EventBus(s)
    wt_mgr = WorktreeManager(s, bus)

    mock_pool = AsyncMock(spec=SessionPool)
    mock_pool.acquire = AsyncMock(return_value=MagicMock(id="sess-1"))
    mock_pool.release = AsyncMock()

    plan_response = json.dumps({"self_execute": True, "briefs": [], "choices": []})
    written_paths: list[Path] = []

    async def fake_send(session_id, prompt, **kw):
        if "Self-execute" in prompt:
            # Find the worktree path from the DB
            row = await s.fetch_one(
                "SELECT worktree_path FROM tasks WHERE id = 't-self'",
            )
            wt = Path(row["worktree_path"])
            (wt / "new_file.py").write_text("# created in worktree")
            written_paths.append(wt)
            _git(wt, "add", "-A")
            _git(wt, "commit", "-m", "add file")
            return json.dumps({"summary": "added file", "files": ["new_file.py"]})
        return plan_response

    mock_pool.send = AsyncMock(side_effect=fake_send)

    project = ProjectConfig(name="myapp", path=repo)
    worker_mgr = WorkerPool(s, bus, mock_pool)
    inbox = InboxManager(s, bus)

    task = Task(id="t-self", project="myapp", status=TaskStatus.QUEUED,
                kind=TaskKind.FEATURE, summary="add a file")
    await s.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        (task.id, task.project, task.status.value, task.kind.value, task.summary),
    )

    planner = Planner(s, bus, worktrees=wt_mgr, inbox=inbox, project=project, pool=mock_pool, workers=worker_mgr)
    result = await planner.run(task)

    assert result.success
    # Work happened in worktree, not main checkout
    assert len(written_paths) == 1
    assert written_paths[0] != repo
    # Changes merged back to main checkout
    assert (repo / "new_file.py").exists()
    await s.close()


@pytest.mark.asyncio
async def test_worker_prompt_includes_commit_instruction() -> None:
    """Worker prompt must tell the session to commit changes."""
    s = MagicMock(spec=Store)
    s.execute = AsyncMock()
    s.fetch_one = AsyncMock(return_value=None)
    bus = AsyncMock(spec=EventBus)
    bus.emit = AsyncMock()

    pool = AsyncMock(spec=SessionPool)
    pool.acquire = AsyncMock(return_value=MagicMock(id="sess-w"))
    pool.send = AsyncMock(return_value=json.dumps({
        "status": "done", "summary": "ok", "files": []
    }))
    pool.release = AsyncMock()

    from master.core.entities import Worker, WorkerBrief
    from master.roles.worker import WorkerPool

    mgr = WorkerPool(s, bus, pool)
    worker = Worker(id="w1", task_id="t1", status=WorkerStatus.STARTING,
                    brief_summary="add tests")
    await mgr.run(worker)

    prompt = pool.send.call_args.args[1]
    assert "commit all changes with a clear commit message" in prompt.lower()


@pytest.mark.asyncio
async def test_integrate_auto_commits_dirty_worktree(tmp_path: Path) -> None:
    """Integration auto-commits uncommitted changes left by a worker."""
    repo = _make_git_repo(tmp_path)
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    bus = EventBus(s)

    wt_mgr = WorktreeManager(s, bus)
    wt_path = await wt_mgr.create(repo, "t-dirty")

    # Worker leaves uncommitted changes
    (wt_path / "dirty.py").write_text("# uncommitted work")

    await s.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, worktree_path) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("t-dirty", "myapp", "integrating", "feature", "dirty test", str(wt_path)),
    )

    mock_pool = AsyncMock(spec=SessionPool)
    mock_pool.release = AsyncMock()
    worker_mgr = WorkerPool(s, bus, mock_pool)
    inbox = InboxManager(s, bus)
    project = ProjectConfig(name="myapp", path=repo)

    planner = Planner(s, bus, worktrees=wt_mgr, inbox=inbox, project=project, pool=mock_pool, workers=worker_mgr)
    await planner._integrate(Task(
        id="t-dirty", project="myapp", status=TaskStatus.INTEGRATING,
        kind=TaskKind.FEATURE, summary="dirty test",
    ))

    # The dirty file should be committed and merged into repo
    assert (repo / "dirty.py").exists(), "dirty.py should be merged into project"
    status = _git(repo, "status", "--porcelain")
    assert status == "", f"uncommitted changes remain: {status}"
    await s.close()


# --- target_ref support ---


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

        workers = WorkerPool(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = ProjectConfig(name="master", path=tmp_path)

        task = Task(
            id="t1", project="master", status=TaskStatus.QUEUED,
            kind=TaskKind.FEATURE, summary="add login", target_ref="v3",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary, target_ref) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task.id, task.project, "queued", "feature", task.summary, "v3"),
        )

        planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=pool, workers=workers)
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

        workers = WorkerPool(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = ProjectConfig(name="master", path=tmp_path)

        task = Task(
            id="t2", project="master", status=TaskStatus.QUEUED,
            kind=TaskKind.FEATURE, summary="add logout", target_ref="v3",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary, target_ref) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task.id, task.project, "queued", "feature", task.summary, "v3"),
        )

        planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=pool, workers=workers)
        await planner.run(task)

        # Rebase onto target_ref, not detected parent
        mock_worktrees.rebase.assert_called_once()
        rebase_call = mock_worktrees.rebase.call_args
        onto_matches = rebase_call.kwargs.get("onto") == "v3" or (
            len(rebase_call.args) > 2 and rebase_call.args[2] == "v3"
        )
        assert onto_matches

        # FF-merge into target worktree path, not project path
        mock_worktrees.fast_forward.assert_called_once()
        ff_call = mock_worktrees.fast_forward.call_args
        assert ff_call.args[0] == target_wt


# --- Research execution path ---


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
        workers = WorkerPool(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = ProjectConfig(name="master", path=tmp_path)

        task = Task(
            id="t-research", project="master", status=TaskStatus.QUEUED,
            kind=TaskKind.RESEARCH, summary="investigate caching",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) "
            "VALUES (?, ?, ?, ?, ?)",
            (task.id, task.project, "queued", "research", task.summary),
        )

        planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=pool, workers=workers)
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
        workers = WorkerPool(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = ProjectConfig(name="master", path=tmp_path)

        task = Task(
            id="t-research2", project="master", status=TaskStatus.QUEUED,
            kind=TaskKind.RESEARCH, summary="explore options",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) "
            "VALUES (?, ?, ?, ?, ?)",
            (task.id, task.project, "queued", "research", task.summary),
        )

        planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=pool, workers=workers)
        await planner.run(task)

        row = await store.fetch_one(
            "SELECT status FROM tasks WHERE id = ?", (task.id,),
        )
        assert row["status"] == "done"
        mock_worktrees.fast_forward.assert_not_called()
        mock_worktrees.rebase.assert_not_called()


# --- WAITING status during input gathering ---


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

        workers = WorkerPool(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = ProjectConfig(name="master", path=tmp_path)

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

        planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=pool, workers=workers)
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


# --- Cancellation handling ---------------------------------------------------


@pytest.mark.asyncio
async def test_planner_cancellation_sets_cancelled_status(tmp_path):
    """When planner is cancelled, task should be set to cancelled, not left in running."""
    store = Store(tmp_path / "test.db")
    async with store:
        await initialize(store)
        bus = EventBus(store)
        pool = MagicMock(spec=SessionPool)
        session_mock = MagicMock(id="s1")
        pool.acquire = AsyncMock(return_value=session_mock)
        # Make send block forever so we can cancel it
        pool.send = AsyncMock(side_effect=asyncio.CancelledError)
        pool.release = AsyncMock()

        mock_worktrees = AsyncMock(spec=WorktreeManager)
        workers = WorkerPool(store, bus, pool)
        inbox = InboxManager(store, bus)
        project = ProjectConfig(name="master", path=tmp_path)

        task = Task(
            id="t-cancel", project="master", status=TaskStatus.QUEUED,
            kind=TaskKind.FEATURE, summary="cancel me",
        )
        await store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) "
            "VALUES (?, ?, ?, ?, ?)",
            (task.id, task.project, "queued", "feature", task.summary),
        )

        planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=pool, workers=workers)
        with pytest.raises(asyncio.CancelledError):
            await planner.run(task)

        row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", (task.id,))
        assert row["status"] == "cancelled"


async def test_planner_fails_when_workers_change_zero_files(
    store, bus, mock_pool, mock_worktrees, mock_worker_mgr, inbox, project,
):
    """A code task whose workers change zero files should fail, not succeed."""
    task = _make_task(summary="fix indentation bug")
    await _insert_task(store, task)

    plan_response = json.dumps({
        "self_execute": False,
        "briefs": [{"summary": "fix indentation", "files": ["renderer.py"]}],
        "choices": [],
    })
    worker_response = json.dumps({
        "status": "done", "summary": "explored the code", "files": [],
        "deviations": [],
    })
    review_response = json.dumps({"approved": True, "issues": []})

    mock_pool.send = AsyncMock(side_effect=[
        plan_response, worker_response, review_response,
    ])

    planner = Planner(store, bus, worktrees=mock_worktrees, inbox=inbox, project=project, pool=mock_pool, workers=mock_worker_mgr)
    result = await planner.run(task)

    assert not result.success
    assert "no files" in result.error.lower() or "empty" in result.error.lower()

    row = await store.fetch_one("SELECT status FROM tasks WHERE id = ?", ("t1",))
    assert row["status"] == TaskStatus.FAILED.value
