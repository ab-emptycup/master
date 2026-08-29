"""Tests for /add, /cancel, /revert commands."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.config import MasterConfig, ProjectConfig


def write_config(path: Path, project_path: Path) -> Path:
    path.write_text(
        f"""[master]
data_dir = "runtime-data"
opencode_command = "true"

[[projects]]
name = "alpha"
path = "{project_path}"
aliases = ["a"]
max_workers = 3
""",
        encoding="utf-8",
    )
    return path


class TestParseAddArg:
    """Test the argument parsing logic for /add."""

    def test_path_without_branch(self):
        from master.app import MasterApp
        app = MasterApp.__new__(MasterApp)
        target, branch = app._parse_add_arg("/Users/ab/work/foo")
        assert target == "/Users/ab/work/foo"
        assert branch is None

    def test_path_with_branch(self):
        from master.app import MasterApp
        app = MasterApp.__new__(MasterApp)
        target, branch = app._parse_add_arg("/Users/ab/work/foo:develop")
        assert target == "/Users/ab/work/foo"
        assert branch == "develop"

    def test_project_with_branch(self):
        from master.app import MasterApp
        app = MasterApp.__new__(MasterApp)
        target, branch = app._parse_add_arg("podium:feature-v2")
        assert target == "podium"
        assert branch == "feature-v2"

    def test_tilde_path(self):
        from master.app import MasterApp
        app = MasterApp.__new__(MasterApp)
        assert app._is_path("~/work/foo")

    def test_relative_path(self):
        from master.app import MasterApp
        app = MasterApp.__new__(MasterApp)
        assert app._is_path("./foo")

    def test_project_name(self):
        from master.app import MasterApp
        app = MasterApp.__new__(MasterApp)
        assert not app._is_path("podium")


class TestConfigAddProject:
    def test_add_project(self, tmp_path: Path):
        config = MasterConfig.load(write_config(tmp_path / "master.toml", tmp_path))
        new = ProjectConfig(name="beta", path=tmp_path)
        updated = config.add_project(new)
        assert len(updated.projects) == 2
        assert updated.project("beta").name == "beta"
        assert len(config.projects) == 1

    def test_update_project_default_branch(self, tmp_path: Path):
        config = MasterConfig.load(write_config(tmp_path / "master.toml", tmp_path))
        updated = config.update_project("alpha", default_branch="develop")
        assert updated.project("alpha").default_branch == "develop"
        assert config.project("alpha").default_branch is None

    def test_save_roundtrips(self, tmp_path: Path):
        path = write_config(tmp_path / "master.toml", tmp_path)
        config = MasterConfig.load(path)
        new = ProjectConfig(
            name="beta", path=tmp_path,
            bootstrap="pip install -e .",
            branches=("main", "develop"),
            default_branch="main",
        )
        updated = config.add_project(new)
        updated.save(path)
        reloaded = MasterConfig.load(path)
        assert len(reloaded.projects) == 2
        beta = reloaded.project("beta")
        assert beta.bootstrap == "pip install -e ."
        assert beta.branches == ("main", "develop")
        assert beta.default_branch == "main"

    def test_save_preserves_settings(self, tmp_path: Path):
        path = tmp_path / "master.toml"
        path.write_text(
            f'[master]\nrouting_timeout = 25.0\n\n'
            f'[[projects]]\nname = "alpha"\npath = "{tmp_path}"\n',
            encoding="utf-8",
        )
        config = MasterConfig.load(path)
        config.save(path)
        reloaded = MasterConfig.load(path)
        assert reloaded.routing_timeout == 25.0


class TestWorktreePath:
    def test_master_rooted_path(self):
        from master.worktree.manager import WorktreeManager
        wm = WorktreeManager(MagicMock(), MagicMock(), master_root=Path("/root"))
        result = wm.worktree_path(Path("/work/podium"), "fix-abc", project_name="podium")
        assert result == Path("/root/projects/podium/fix-abc")

    def test_fallback_sibling_path(self):
        from master.worktree.manager import WorktreeManager
        wm = WorktreeManager(MagicMock(), MagicMock())
        result = wm.worktree_path(Path("/work/podium"), "fix-abc")
        assert result == Path("/work/fix-abc")

    def test_fallback_when_no_project_name(self):
        from master.worktree.manager import WorktreeManager
        wm = WorktreeManager(MagicMock(), MagicMock(), master_root=Path("/root"))
        result = wm.worktree_path(Path("/work/podium"), "fix-abc")
        assert result == Path("/work/fix-abc")


class TestTaskCreatedEvent:
    def test_renderer_shows_project_branch_summary(self):
        from master.events.types import EventRecord, EventType
        from master.ui.renderer import StreamRenderer

        renderer = StreamRenderer()
        event = EventRecord(
            id=1, timestamp="2024-01-01T00:00:00",
            type=EventType.TASK_CREATED,
            project="podium", task_id="fix-abc",
            worker_id=None,
            data={"summary": "Fix login", "branch": "develop"},
        )
        line = renderer.render(event)
        assert line is not None
        text = str(line)
        assert "podium:develop" in text
        assert "Fix login" in text
        assert "→" in text


class TestCancelTask:
    @pytest.mark.asyncio
    async def test_cancel_finds_latest_active(self):
        from master.app import MasterApp
        app = MasterApp.__new__(MasterApp)
        app._store = AsyncMock()
        app._tui = MagicMock()
        app._inbox = None
        app._supervisor = None
        app._worktrees = None
        app._bus = None

        app._store.fetch_one = AsyncMock(return_value={
            "id": "fix-abc", "project": "alpha", "summary": "Fix login",
            "status": "running",
        })

        task = await app._find_task(None, active_only=True)
        assert task is not None
        assert task["id"] == "fix-abc"

    @pytest.mark.asyncio
    async def test_cancel_fuzzy_match(self):
        from master.app import MasterApp
        app = MasterApp.__new__(MasterApp)
        app._store = AsyncMock()
        app._tui = MagicMock()

        app._store.fetch_one = AsyncMock(return_value=None)
        app._store.fetch_all = AsyncMock(return_value=[
            {"id": "fix-login-abc", "summary": "Fix login validation", "status": "running"},
        ])

        task = await app._find_task("login", active_only=True)
        assert task is not None
        assert task["id"] == "fix-login-abc"

    @pytest.mark.asyncio
    async def test_cancel_ambiguous_shows_candidates(self):
        from master.app import MasterApp
        app = MasterApp.__new__(MasterApp)
        app._store = AsyncMock()
        app._tui = MagicMock()

        app._store.fetch_one = AsyncMock(return_value=None)
        app._store.fetch_all = AsyncMock(return_value=[
            {"id": "fix-1", "summary": "Fix login page", "status": "running"},
            {"id": "fix-2", "summary": "Fix login API", "status": "running"},
        ])

        task = await app._find_task("login", active_only=True)
        assert task is None
        app._tui.add_event.assert_called()
        call_text = str(app._tui.add_event.call_args)
        assert "ambiguous" in call_text
