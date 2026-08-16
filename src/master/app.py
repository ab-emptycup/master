from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from master.cli.socket import LiveServer
from master.config import MasterConfig
from master.hygiene.policy import HygieneConfig
from master.hygiene.service import HygieneService
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceRecorder
from master.intelligence.learnings import LearningExtractor
from master.recovery.startup import StartupRecovery
from master.roles.master import MasterRouter
from master.roles.planner import Planner, ProjectConfig as PlannerProjectConfig
from master.roles.worker import WorkerManager
from master.sessions.client import OpenCodeClient
from master.sessions.pool import SessionPool
from master.ui.app import MasterTUI
from master.ui.renderer import StreamRenderer
from master.worktree.manager import WorktreeManager


class MasterApp:
    def __init__(self, config: MasterConfig) -> None:
        self._config = config
        self._store: Store | None = None
        self._bus: EventBus | None = None
        self._pool: SessionPool | None = None
        self._router: MasterRouter | None = None
        self._inbox: InboxManager | None = None
        self._worktrees: WorktreeManager | None = None
        self._workers: WorkerManager | None = None
        self._experiences: ExperienceRecorder | None = None
        self._learnings: LearningExtractor | None = None
        self._tui: MasterTUI | None = None
        self._live_server: LiveServer | None = None
        self._hygiene: HygieneService | None = None
        self._planner_tasks: set[asyncio.Task] = set()

    async def start(self) -> None:
        self._config.data_dir.mkdir(parents=True, exist_ok=True)
        db_path = self._config.data_dir / "master.db"

        self._store = Store(db_path)
        await self._store.open()
        await initialize(self._store)

        self._bus = EventBus(self._store)

        client = OpenCodeClient(self._config.opencode_command)
        self._pool = SessionPool(self._store, self._bus, client)
        await self._pool.warmup()

        self._worktrees = WorktreeManager(self._store, self._bus)
        self._workers = WorkerManager(self._store, self._bus, self._pool)
        self._inbox = InboxManager(self._store, self._bus)

        self._experiences = ExperienceRecorder(self._store, self._bus)
        self._learnings = LearningExtractor(
            self._store, self._bus, self._inbox, self._experiences,
        )

        self._router = MasterRouter(
            self._store, self._bus, self._pool, self._config.projects,
            batch_window=self._config.batch_window,
        )

        recovery = StartupRecovery(
            self._store, self._bus, self._pool, self._worktrees,
        )
        await recovery.clean_stale_sessions()
        actions = await recovery.scan()
        if actions:
            await recovery.apply(actions)

        hygiene_config = HygieneConfig()
        self._hygiene = HygieneService(
            self._store, self._bus, self._pool,
            self._worktrees, self._inbox, hygiene_config,
        )
        await self._hygiene.start()

        renderer = StreamRenderer()
        self._tui = MasterTUI(
            on_input=self._handle_input,
            on_answer=self._handle_answer,
        )

        socket_path = self._config.data_dir / "master.sock"
        self._live_server = LiveServer(socket_path, self)
        await self._live_server.start()

    async def stop(self) -> None:
        if self._hygiene:
            await self._hygiene.stop()
        if self._live_server:
            await self._live_server.stop()
        if self._router:
            await self._router.stop_batching()
        if self._pool:
            await self._pool.shutdown()
        if self._store:
            await self._store.close()

    async def run(self) -> None:
        await self.start()
        try:
            if self._router:
                await self._router.start_batching()
            if self._tui:
                await self._tui.run_async()
        finally:
            await self.stop()

    async def _handle_input(self, text: str) -> None:
        if not self._router:
            return
        route = await self._router.route(text)
        project_cfg = self._find_project(route.project)
        if not project_cfg:
            return

        planner_cfg = PlannerProjectConfig(
            name=project_cfg.name,
            path=project_cfg.path,
            aliases=project_cfg.aliases,
            max_workers=project_cfg.max_workers,
        )
        planner = Planner(
            self._store, self._bus, self._pool,
            self._worktrees, self._workers,
            self._inbox, planner_cfg,
        )
        from master.core.enums import TaskKind, TaskStatus
        from master.core.entities import Task, make_task_id
        task = Task(
            id=make_task_id(route.summary),
            project=route.project,
            status=TaskStatus.QUEUED,
            kind=TaskKind(route.kind) if isinstance(route.kind, str) else route.kind,
            summary=route.summary,
        )
        await self._store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            (task.id, task.project, task.status.value, task.kind.value, task.summary),
        )
        t = asyncio.create_task(planner.run(task), name=f"planner:{task.id}")
        self._planner_tasks.add(t)
        t.add_done_callback(self._on_planner_done)

    async def _handle_answer(self, card_id: str, answers: list) -> None:
        if self._inbox:
            await self._inbox.answer(card_id, answers)

    def _on_planner_done(self, task: asyncio.Task) -> None:
        self._planner_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            logger.error("planner %s crashed: %s", task.get_name(), exc, exc_info=exc)

    def _find_project(self, name: str) -> Any:
        for p in self._config.projects:
            if p.name == name:
                return p
        return None
