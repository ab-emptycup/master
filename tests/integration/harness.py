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
