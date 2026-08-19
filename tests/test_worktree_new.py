from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.worktree.manager import WorktreeManager, RebaseResult, run_git


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo,
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def make_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "test@test.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("# Test")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")
    return repo


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    async with s:
        await initialize(s)
        yield s


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def wt(store: Store, bus: EventBus) -> WorktreeManager:
    return WorktreeManager(store, bus)


def test_branch_name_follows_convention(wt: WorktreeManager) -> None:
    assert wt.branch_name("abc123", 1) == "m/abc123/1"
    assert wt.branch_name("xyz", 0) == "m/xyz/0"


def test_worktree_path_follows_convention(wt: WorktreeManager, tmp_path: Path) -> None:
    result = wt.worktree_path(tmp_path / "myapp", "abc123")
    assert result == tmp_path / "abc123"


@pytest.mark.asyncio
async def test_create_worktree(wt: WorktreeManager, tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    wt_path = await wt.create(repo, "t1")
    assert wt_path.exists()
    assert wt_path == repo.parent / "t1"
    # Verify the branch was created
    branches = git(repo, "branch", "--list")
    assert "m/t1/0" in branches


@pytest.mark.asyncio
async def test_cleanup_removes_worktree(wt: WorktreeManager, tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    wt_path = await wt.create(repo, "t1")
    assert wt_path.exists()
    await wt.cleanup("t1", project_path=repo, worktree_path=wt_path)
    assert not wt_path.exists()


@pytest.mark.asyncio
async def test_create_allows_work_in_worktree(wt: WorktreeManager, tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    wt_path = await wt.create(repo, "t1")
    # Write a file in the worktree and commit
    (wt_path / "new.py").write_text("print('hello')")
    git(wt_path, "add", ".")
    git(wt_path, "commit", "-m", "add new.py")
    # Verify commit is on the task branch, not main
    log = git(wt_path, "log", "--oneline")
    assert "add new.py" in log
    main_log = git(repo, "log", "--oneline")
    assert "add new.py" not in main_log


@pytest.mark.asyncio
async def test_rebase_success(wt: WorktreeManager, tmp_path: Path, store: Store) -> None:
    repo = make_repo(tmp_path)
    wt_path = await wt.create(repo, "t1")
    (wt_path / "feature.py").write_text("# feature")
    git(wt_path, "add", ".")
    git(wt_path, "commit", "-m", "add feature")
    result = await wt.rebase(wt_path, "t1", onto="main")
    assert result.success
    assert result.conflicts == []


@pytest.mark.asyncio
async def test_rebase_conflict(wt: WorktreeManager, tmp_path: Path, store: Store) -> None:
    repo = make_repo(tmp_path)
    wt_path = await wt.create(repo, "t1")
    # Edit README in worktree
    (wt_path / "README.md").write_text("# Worktree change")
    git(wt_path, "add", ".")
    git(wt_path, "commit", "-m", "worktree edit")
    # Edit same file on main
    (repo / "README.md").write_text("# Main change")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "main edit")
    result = await wt.rebase(wt_path, "t1", onto="main")
    assert not result.success
    assert len(result.conflicts) > 0


@pytest.mark.asyncio
async def test_rebase_no_commits_ahead(wt: WorktreeManager, tmp_path: Path, store: Store) -> None:
    """Rebase when worktree has no commits ahead of main — should not crash."""
    repo = make_repo(tmp_path)
    wt_path = await wt.create(repo, "t1")
    result = await wt.rebase(wt_path, "t1", onto="main")
    assert result.success


@pytest.mark.asyncio
async def test_fast_forward(wt: WorktreeManager, tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    wt_path = await wt.create(repo, "t1")
    (wt_path / "feature.py").write_text("# feature")
    git(wt_path, "add", ".")
    git(wt_path, "commit", "-m", "add feature")
    changed = await wt.fast_forward(repo, wt_path, "t1")
    assert "feature.py" in changed
    # Verify main now has the file
    assert (repo / "feature.py").exists()


@pytest.mark.asyncio
async def test_fast_forward_emits_merge_event(wt: WorktreeManager, tmp_path: Path, bus: EventBus, store: Store) -> None:
    repo = make_repo(tmp_path)
    wt_path = await wt.create(repo, "t1")
    (wt_path / "a.py").write_text("a")
    git(wt_path, "add", ".")
    git(wt_path, "commit", "-m", "add a")
    await wt.fast_forward(repo, wt_path, "t1")
    events = await bus.query(types=[EventType.MERGE_COMPLETE])
    assert len(events) == 1
    assert events[0].data["count"] == 1
    assert "a.py" in events[0].data["files"]


@pytest.mark.asyncio
async def test_cleanup_emits_event(wt: WorktreeManager, tmp_path: Path, bus: EventBus, store: Store) -> None:
    repo = make_repo(tmp_path)
    wt_path = await wt.create(repo, "t1")
    await wt.cleanup("t1", project_path=repo, worktree_path=wt_path)
    events = await bus.query(types=[EventType.CLEANUP_COMPLETE])
    assert len(events) == 1
    assert events[0].task_id == "t1"


@pytest.mark.asyncio
async def test_cleanup_deletes_branches(wt: WorktreeManager, tmp_path: Path) -> None:
    """Cleanup removes task branches after removing the worktree."""
    repo = make_repo(tmp_path)
    wt_path = await wt.create(repo, "t1")
    # Verify branch exists
    branches = await run_git("branch", "--list", "m/t1/*", cwd=repo)
    assert "m/t1/0" in branches

    await wt.cleanup("t1", project_path=repo, worktree_path=wt_path)

    # Branch should be gone
    branches = await run_git("branch", "--list", "m/t1/*", cwd=repo)
    assert "m/t1/0" not in branches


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
