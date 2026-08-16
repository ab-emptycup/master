from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.hygiene.service import GitCleaner


def _git(args: list[str], cwd: Path) -> str:
    r = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _make_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    _git(["init", "-b", "main"], cwd=repo)
    _git(["config", "user.email", "test@test.com"], cwd=repo)
    _git(["config", "user.name", "Test"], cwd=repo)
    (repo / "README.md").write_text("init")
    _git(["add", "."], cwd=repo)
    _git(["commit", "-m", "init"], cwd=repo)
    return repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _make_repo(tmp_path)


@pytest.fixture
async def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    yield s
    await s.close()


@pytest.fixture
async def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def cleaner(store: Store, bus: EventBus) -> GitCleaner:
    return GitCleaner(store, bus)


# --- clean_branches tests ---

@pytest.mark.asyncio
async def test_clean_branches_deletes_orphaned(repo: Path, store: Store, bus: EventBus, cleaner: GitCleaner) -> None:
    """Branches for tasks in terminal state get deleted."""
    # Create a branch matching m/{task_id}/0
    _git(["branch", "m/t_done/0"], cwd=repo)
    _git(["branch", "m/t_done/1"], cwd=repo)
    # Insert task as done
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t_done", "repo", "done", "feature", "finished task"),
    )
    branches_before = _git(["branch", "--list", "m/*"], cwd=repo)
    assert "m/t_done/0" in branches_before

    count = await cleaner.clean_branches(repo)

    branches_after = _git(["branch", "--list", "m/*"], cwd=repo)
    assert "m/t_done" not in branches_after
    assert count == 2


@pytest.mark.asyncio
async def test_clean_branches_skips_active(repo: Path, store: Store, bus: EventBus, cleaner: GitCleaner) -> None:
    """Branches for active tasks are not deleted."""
    _git(["branch", "m/t_active/0"], cwd=repo)
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t_active", "repo", "running", "feature", "active task"),
    )

    count = await cleaner.clean_branches(repo)

    branches = _git(["branch", "--list", "m/*"], cwd=repo)
    assert "m/t_active/0" in branches
    assert count == 0


@pytest.mark.asyncio
async def test_clean_branches_deletes_unknown_task(repo: Path, store: Store, bus: EventBus, cleaner: GitCleaner) -> None:
    """Branches for tasks not in DB get deleted (orphaned)."""
    _git(["branch", "m/t_unknown/0"], cwd=repo)

    count = await cleaner.clean_branches(repo)

    branches = _git(["branch", "--list", "m/*"], cwd=repo)
    assert "m/t_unknown" not in branches
    assert count == 1


@pytest.mark.asyncio
async def test_clean_branches_emits_event(repo: Path, store: Store, bus: EventBus, cleaner: GitCleaner) -> None:
    """Branch cleanup emits hygiene_branch_cleaned event."""
    _git(["branch", "m/t_old/0"], cwd=repo)
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t_old", "repo", "failed", "feature", "failed task"),
    )

    events_before = await bus.query(types=[EventType.HYGIENE_BRANCH_CLEANED])
    await cleaner.clean_branches(repo)
    events_after = await bus.query(types=[EventType.HYGIENE_BRANCH_CLEANED])
    assert len(events_after) > len(events_before)


# --- clean_worktrees tests ---

@pytest.mark.asyncio
async def test_clean_worktrees_removes_clean_orphan(repo: Path, store: Store, bus: EventBus, cleaner: GitCleaner) -> None:
    """Clean worktree for terminal task is removed without rescue."""
    wt_dir = repo / ".worktrees"
    wt_dir.mkdir()
    wt_path = wt_dir / "t_done"
    _git(["worktree", "add", "-b", "m/t_done/0", str(wt_path), "HEAD"], cwd=repo)
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t_done", "repo", "done", "feature", "done"),
    )

    cleaned, rescued = await cleaner.clean_worktrees(repo)

    assert not wt_path.exists()
    assert cleaned == 1
    assert rescued == 0


@pytest.mark.asyncio
async def test_clean_worktrees_skips_active(repo: Path, store: Store, bus: EventBus, cleaner: GitCleaner) -> None:
    """Worktrees for active tasks are never cleaned."""
    wt_dir = repo / ".worktrees"
    wt_dir.mkdir()
    wt_path = wt_dir / "t_active"
    _git(["worktree", "add", "-b", "m/t_active/0", str(wt_path), "HEAD"], cwd=repo)
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t_active", "repo", "running", "feature", "running"),
    )

    cleaned, rescued = await cleaner.clean_worktrees(repo)

    assert wt_path.exists()
    assert cleaned == 0
    assert rescued == 0


@pytest.mark.asyncio
async def test_clean_worktrees_rescues_dirty(repo: Path, store: Store, bus: EventBus, cleaner: GitCleaner) -> None:
    """Dirty worktree for terminal task rescues work to orphan branch."""
    wt_dir = repo / ".worktrees"
    wt_dir.mkdir()
    wt_path = wt_dir / "t_failed"
    _git(["worktree", "add", "-b", "m/t_failed/0", str(wt_path), "HEAD"], cwd=repo)
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t_failed", "repo", "failed", "feature", "failed"),
    )
    # Make the worktree dirty
    (wt_path / "uncommitted.py").write_text("important_work = True")

    cleaned, rescued = await cleaner.clean_worktrees(repo)

    # Worktree removed
    assert not wt_path.exists()
    assert cleaned == 1
    assert rescued == 1
    # Rescue branch exists
    branches = _git(["branch", "--list", "hygiene/rescued/*"], cwd=repo)
    assert "hygiene/rescued/t_failed" in branches
    # Rescue branch contains the uncommitted file
    content = _git(["show", "hygiene/rescued/t_failed:uncommitted.py"], cwd=repo)
    assert "important_work" in content


@pytest.mark.asyncio
async def test_clean_worktrees_emits_rescue_event(repo: Path, store: Store, bus: EventBus, cleaner: GitCleaner) -> None:
    """Rescuing uncommitted work emits hygiene_uncommitted_rescued."""
    wt_dir = repo / ".worktrees"
    wt_dir.mkdir()
    wt_path = wt_dir / "t_dirty"
    _git(["worktree", "add", "-b", "m/t_dirty/0", str(wt_path), "HEAD"], cwd=repo)
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t_dirty", "repo", "cancelled", "feature", "cancelled"),
    )
    (wt_path / "partial.py").write_text("x = 1")

    await cleaner.clean_worktrees(repo)

    events = await bus.query(types=[EventType.HYGIENE_UNCOMMITTED_RESCUED])
    assert len(events) >= 1
    assert events[0].data.get("branch") == "hygiene/rescued/t_dirty"


@pytest.mark.asyncio
async def test_clean_worktrees_unknown_task(repo: Path, store: Store, bus: EventBus, cleaner: GitCleaner) -> None:
    """Worktree for task not in DB is treated as orphaned and cleaned."""
    wt_dir = repo / ".worktrees"
    wt_dir.mkdir()
    wt_path = wt_dir / "t_ghost"
    _git(["worktree", "add", "-b", "m/t_ghost/0", str(wt_path), "HEAD"], cwd=repo)

    cleaned, rescued = await cleaner.clean_worktrees(repo)

    assert not wt_path.exists()
    assert cleaned == 1


@pytest.mark.asyncio
async def test_clean_worktrees_emits_cleaned_event(repo: Path, store: Store, bus: EventBus, cleaner: GitCleaner) -> None:
    """Clean worktree removal emits hygiene_worktree_cleaned."""
    wt_dir = repo / ".worktrees"
    wt_dir.mkdir()
    wt_path = wt_dir / "t_clean"
    _git(["worktree", "add", "-b", "m/t_clean/0", str(wt_path), "HEAD"], cwd=repo)
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
        ("t_clean", "repo", "done", "feature", "done"),
    )

    await cleaner.clean_worktrees(repo)

    events = await bus.query(types=[EventType.HYGIENE_WORKTREE_CLEANED])
    assert len(events) >= 1
