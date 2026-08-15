from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from master.config import ProjectConfig
from master.core.models import RuntimeState
from master.core.queue import NotificationBus
from master.harness.manager import ProjectManager
from master.harness.session import SessionRegistry
from master.harness.worktree import WorktreeManager
from master.learning.preferences import PreferenceStore
from master.tracking.backlog import Backlog
from master.tracking.tasks import Task, TaskState

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_OPENCODE_E2E") != "1" or shutil.which("opencode") is None,
    reason="set RUN_OPENCODE_E2E=1 to run the real OpenCode workflow",
)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.mark.asyncio
async def test_real_manager_worker_integration(tmp_path: Path) -> None:
    repo = tmp_path / "project"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.email", "master-e2e@example.com")
    git(repo, "config", "user.name", "Master E2E")
    (repo / "README.md").write_text("# E2E project\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "initial")

    state = RuntimeState()
    registry = SessionRegistry("opencode", state, lambda: None)
    notifications = NotificationBus(tmp_path / "notifications.jsonl")
    backlog = Backlog(tmp_path / "backlog.md", "e2e")
    task = Task.create(
        "Add greeting file",
        "Create greeting.txt containing exactly: hello from master (with a trailing newline).",
    )
    backlog.add(task)
    manager = ProjectManager(
        ProjectConfig("e2e", repo, max_workers=1),
        registry,
        WorktreeManager(tmp_path / "worktrees"),
        PreferenceStore(tmp_path / "preferences"),
        notifications,
        asyncio.Semaphore(1),
    )

    try:
        await asyncio.wait_for(manager.execute(task, backlog), timeout=600)
        await asyncio.wait_for(manager.await_reviews(), timeout=600)
    finally:
        await registry.stop_all()

    messages = " | ".join(item.message for item in notifications.history)
    assert backlog.get(task.id).state is TaskState.DONE, messages
    assert (repo / "greeting.txt").read_text(encoding="utf-8") == "hello from master\n"
