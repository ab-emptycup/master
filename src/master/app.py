from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from typing import Any

from rich.text import Text

from master.cli.socket import LiveServer
from master.config import MasterConfig
from master.core.entities import Task, make_task_id
from master.core.enums import BrainstormStatus
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventRecord, EventType
from master.harness.brainstorm import ResearcherPool
from master.hygiene.policy import HygieneConfig
from master.hygiene.service import HygieneService
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceRecorder
from master.intelligence.learnings import LearningExtractor
from master.recovery.startup import StartupRecovery
from master.roles.master import MasterRouter
from master.roles.planner import Planner
from master.roles.planner import ProjectConfig as PlannerProjectConfig
from master.roles.worker import WorkerPool
from master.sessions.factory import create_routing_backend
from master.sessions.pool import SessionPool
from master.ui.app import MasterTUI
from master.ui.renderer import StreamRenderer
from master.worktree.manager import WorktreeManager

logger = logging.getLogger(__name__)


def _format_tokens(n: int) -> str:
    if n <= 0:
        return ""
    if n < 1000:
        return f" [{n}]"
    if n < 1_000_000:
        return f" [{n / 1000:.1f}K]"
    return f" [{n / 1_000_000:.1f}M]"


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


class MasterApp:
    def __init__(self, config: MasterConfig) -> None:
        self._config = config
        self._store: Store | None = None
        self._bus: EventBus | None = None
        self._pool: SessionPool | None = None
        self._router: MasterRouter | None = None
        self._inbox: InboxManager | None = None
        self._researcher_pool: ResearcherPool | None = None
        self._worktrees: WorktreeManager | None = None
        self._workers: WorkerPool | None = None
        self._experiences: ExperienceRecorder | None = None
        self._learnings: LearningExtractor | None = None
        self._hygiene: HygieneService | None = None
        self._tui: MasterTUI | None = None
        self._live_server: LiveServer | None = None
        self._planner_tasks: set[asyncio.Task] = set()
        self._background_tasks: list[asyncio.Task] = []
        self._queue_cleared = False
        self._queue_project: str | None = None

    async def start(self) -> None:
        self._config.data_dir.mkdir(parents=True, exist_ok=True)
        db_path = self._config.data_dir / "master.db"

        self._store = Store(db_path)
        await self._store.open()
        await initialize(self._store)

        self._bus = EventBus(self._store)

        backend = create_routing_backend(
            self._config.backends,
            opencode_command=self._config.opencode_command,
        )
        self._pool = SessionPool(self._store, self._bus, backend)
        self._background_tasks.append(asyncio.create_task(self._pool.warmup()))

        self._worktrees = WorktreeManager(self._store, self._bus)
        self._workers = WorkerPool(
            self._store, self._bus, self._pool, model=self._config.models.worker,
        )
        self._inbox = InboxManager(self._store, self._bus)
        self._experiences = ExperienceRecorder(self._store, self._bus)
        self._researcher_pool = ResearcherPool(
            store=self._store, bus=self._bus, inbox=self._inbox,
            session_pool=self._pool, data_dir=self._config.data_dir,
            experiences=self._experiences,
        )

        self._learnings = LearningExtractor(
            self._store, self._bus, self._inbox, self._experiences,
        )

        self._router = MasterRouter(
            self._store, self._bus, self._pool, self._config.projects,
            batch_window=self._config.batch_window,
            model=self._config.models.router,
            worktrees=self._worktrees,
        )

        recovery = StartupRecovery(
            self._store, self._bus, self._pool, self._worktrees,
        )
        actions = await recovery.scan()
        if actions:
            await recovery.apply(actions)
            await self._resume_recovered_tasks()

        renderer = StreamRenderer()
        self._tui = MasterTUI(
            on_input=self._handle_input,
            on_answer=self._handle_answer,
            projects=tuple(project.name for project in self._config.projects),
            on_queue_project=self._set_queue_project,
        )

        async def _on_event(record: EventRecord) -> None:
            if not self._tui or not self._tui.is_running:
                return
            rendered = renderer.render(record)
            if rendered is not None:
                self._tui.add_event(record, rendered)
            if record.type in {
                EventType.QUESTIONS_QUEUED,
                EventType.QUESTIONS_ANSWERED,
                EventType.HYGIENE_INBOX_EXPIRED,
                EventType.BRAINSTORM_ROUND_PRESENTED,
            }:
                cards = await self._inbox.pending()
                self._tui.set_inbox_cards(cards)

        self._bus.subscribe(_on_event)

        hygiene_config = HygieneConfig()
        self._hygiene = HygieneService(
            self._store, self._bus, self._pool,
            self._worktrees, self._inbox, hygiene_config,
        )

        socket_path = self._config.data_dir / "master.sock"
        self._live_server = LiveServer(socket_path, self)
        await self._live_server.start()

    async def _resume_recovered_tasks(self) -> None:
        """Spawn planners for tasks that StartupRecovery reset to queued."""
        from master.core.enums import TaskKind, TaskStatus

        rows = await self._store.fetch_all(
            "SELECT id, project, status, kind, summary, target_ref "
            "FROM tasks WHERE status = 'queued'"
        )
        for row in rows:
            project_cfg = self._find_project(row["project"])
            if not project_cfg:
                continue
            planner_cfg = PlannerProjectConfig(
                name=project_cfg.name,
                path=project_cfg.path,
                aliases=project_cfg.aliases,
                max_workers=project_cfg.max_workers,
            )
            planner = Planner(
                self._store, self._bus,
                worktrees=self._worktrees, inbox=self._inbox,
                project=planner_cfg,
                backend=self._config.backends.for_role('planner'),
                model=self._config.models.planner,
                pool=self._pool, workers=self._workers,
            )
            task = Task(
                id=row["id"],
                project=row["project"],
                status=TaskStatus.QUEUED,
                kind=TaskKind(row["kind"]),
                summary=row["summary"],
                target_ref=row.get("target_ref"),
            )
            t = asyncio.create_task(planner.run(task), name=f"planner:{task.id}")
            self._planner_tasks.add(t)
            t.add_done_callback(self._on_planner_done)

    async def _start_background(self) -> None:
        self._background_tasks.append(asyncio.create_task(self._reaper_loop()))
        self._background_tasks.append(asyncio.create_task(self._inbox_watcher_loop()))
        self._background_tasks.append(asyncio.create_task(self._queue_refresh_loop()))
        await self._hygiene.start()

    async def stop(self) -> None:
        for task in self._background_tasks:
            task.cancel()
        for task in self._background_tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._background_tasks.clear()
        if self._hygiene:
            await self._hygiene.stop()
        if self._live_server:
            await self._live_server.stop()
        if self._router:
            await self._router.stop_batching()
        for task in self._planner_tasks:
            task.cancel()
        for task in list(self._planner_tasks):
            with suppress(asyncio.CancelledError):
                await task
        if self._pool:
            await asyncio.shield(self._pool.shutdown())
        if self._store:
            await self._store.close()

    async def run(self) -> None:
        await self.start()
        try:
            if self._router:
                await self._router.start_batching()
            await self._start_background()
            if self._tui:
                await self._tui.run_async()
        finally:
            await self.stop()

    async def _handle_input(self, text: str) -> None:
        stripped = text.strip()
        if stripped.startswith("/"):
            await self._handle_command(stripped)
            return
        if not self._router:
            return
        try:
            items = await self._router.route(text)
        except Exception as exc:
            logger.exception("routing failed for input: %s", text[:80])
            if self._bus:
                await self._bus.emit(
                    EventType.ROUTE_FAILED,
                    data={"reason": str(exc) or type(exc).__name__},
                )
            return

        from master.core.enums import RouteAction, TaskKind, TaskStatus

        for route in items:
            if route.action == RouteAction.ANSWER:
                continue

            if route.action == RouteAction.CLARIFY:
                if self._tui and route.question:
                    self._tui.add_event(None, f"? {route.question}")
                continue

            if route.action == RouteAction.FEEDBACK:
                await self._deliver_feedback(route)
                continue

            if route.action == RouteAction.BRAINSTORM:
                project_cfg = self._find_project(route.project)
                if project_cfg and self._researcher_pool:
                    self._queue_cleared = False
                    await self._researcher_pool.start(
                        project_cfg, route.topic,
                        model=self._config.models.researcher,
                    )
                continue

            project_cfg = self._find_project(route.project)
            if not project_cfg:
                continue

            planner_cfg = PlannerProjectConfig(
                name=project_cfg.name,
                path=project_cfg.path,
                aliases=project_cfg.aliases,
                max_workers=project_cfg.max_workers,
            )
            planner = Planner(
                self._store, self._bus,
                worktrees=self._worktrees, inbox=self._inbox,
                project=planner_cfg,
                backend=self._config.backends.for_role('planner'),
                model=self._config.models.planner,
                pool=self._pool, workers=self._workers,
            )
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
            t = asyncio.create_task(planner.run(task), name=f"planner:{task.id}")
            self._planner_tasks.add(t)
            t.add_done_callback(self._on_planner_done)

    async def _deliver_feedback(self, route) -> None:
        if not route.task_id or not self._store:
            return
        row = await self._store.fetch_one(
            "SELECT planner_session, status, project, summary FROM tasks WHERE id = ?",
            (route.task_id,),
        )
        if not row:
            logger.warning("feedback for task %s: task not found", route.task_id)
            return

        if row["status"] in ("failed", "cancelled"):
            await self._retry_task(row["project"], row["summary"], route.feedback_message)
            return

        if not row["planner_session"]:
            logger.warning("feedback for task %s: no planner session", route.task_id)
            return
        try:
            await self._pool.send(
                row["planner_session"],
                f"User feedback: {route.feedback_message}",
            )
        except Exception:
            logger.exception("failed to deliver feedback to task %s", route.task_id)

    async def _retry_task(self, project: str, original_summary: str, feedback: str) -> None:
        from master.core.enums import TaskKind, TaskStatus

        project_cfg = self._find_project(project)
        if not project_cfg:
            return

        planner_cfg = PlannerProjectConfig(
            name=project_cfg.name,
            path=project_cfg.path,
            aliases=project_cfg.aliases,
            max_workers=project_cfg.max_workers,
        )
        planner = Planner(
            self._store, self._bus,
            worktrees=self._worktrees, inbox=self._inbox,
            project=planner_cfg,
            backend=self._config.backends.for_role("planner"),
            model=self._config.models.planner,
            pool=self._pool, workers=self._workers,
        )
        summary = f"{original_summary} ({feedback})" if feedback else original_summary
        task = Task(
            id=make_task_id(summary),
            project=project,
            status=TaskStatus.QUEUED,
            kind=TaskKind.FEATURE,
            summary=summary,
        )
        self._queue_cleared = False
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
            task_name = task.get_name()
            task_id = task_name.split(":", 1)[1] if ":" in task_name else task_name
            if self._bus and self._store:
                asyncio.create_task(self._emit_task_failed(task_id, str(exc)))

    async def _emit_task_failed(self, task_id: str, reason: str) -> None:
        await self._bus.emit(
            EventType.TASK_FAILED, task_id=task_id,
            data={"reason": reason},
        )
        await self._store.execute(
            "UPDATE tasks SET status = 'failed', "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (task_id,),
        )

    def _find_project(self, name: str) -> Any:
        for p in self._config.projects:
            if p.name == name:
                return p
        return None

    async def _handle_command(self, command: str) -> None:
        cmd = command.split()[0].lower()
        if cmd == "/quit":
            if self._tui:
                self._tui.exit()
            return
        if cmd == "/status":
            if self._store and self._tui:
                active_tasks = await self._store.fetch_val(
                    "SELECT COUNT(*) FROM tasks WHERE status NOT IN ('done', 'failed', 'cancelled')"
                )
                active_workers = await self._store.fetch_val(
                    "SELECT COUNT(*) FROM workers WHERE status IN ('starting', 'running')"
                )
                msg = f"tasks: {active_tasks or 0} active, workers: {active_workers or 0} active"
                self._tui.add_event(None, msg)
            return
        if cmd == "/clear":
            if self._tui:
                self._tui.clear_stream()
            return
        if cmd == "/clearq":
            await self._clear_task_queue()
            return
        if cmd == "/brainstorm":
            await self._handle_brainstorm_command(command)
            return
        if cmd == "/merge":
            await self._handle_merge(command)
            return
        if self._bus:
            await self._bus.emit(
                EventType.ROUTE_FAILED,
                data={"reason": f"unknown command: {cmd}"},
            )

    async def _handle_brainstorm_command(self, command: str) -> None:
        if not self._researcher_pool:
            return
        parts = command.split()
        if len(parts) >= 3 and parts[1] == "cancel":
            session_id = parts[2]
            await self._researcher_pool.cancel(session_id)
            if self._tui:
                self._tui.add_event(None, f"cancelled brainstorm {session_id}")
            return
        sessions = self._researcher_pool.active()
        if not self._tui:
            return
        if not sessions:
            self._tui.add_event(None, "no active brainstorm sessions")
            return
        for s in sessions:
            self._tui.add_event(None, f"● {s.project}:{s.topic} ({s.status.value})")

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
                    None,
                    f"✗ rebase {source_branch} onto {target_branch} failed: "
                    f"{rebase_result.conflicts}",
                )
            return

        changed = await self._worktrees.fast_forward(target_path, source_path, merge_id)
        if self._tui:
            self._tui.add_event(
                None, f"✓ merged {source_branch} → {target_branch} ({len(changed)} files)",
            )

    async def _clear_task_queue(self) -> None:
        if not self._store:
            return

        rows = await self._store.fetch_all(
            "SELECT id FROM tasks WHERE status NOT IN ('done', 'failed', 'cancelled')",
        )
        task_ids = [row["id"] for row in rows]
        await self._store.execute(
            "UPDATE tasks SET status = 'cancelled', "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') "
            "WHERE status NOT IN ('done', 'failed', 'cancelled')",
        )

        planners = list(self._planner_tasks)
        for planner in planners:
            planner.cancel()
        if planners:
            await asyncio.gather(*planners, return_exceptions=True)
            self._planner_tasks.difference_update(planners)

        if task_ids:
            placeholders = ", ".join("?" for _ in task_ids)
            await self._store.execute(
                f"UPDATE inbox SET status = 'expired', "
                "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') "
                f"WHERE status = 'pending' AND task_id IN ({placeholders})",
                tuple(task_ids),
            )
        if self._bus:
            for task_id in task_ids:
                await self._bus.emit(EventType.TASK_CANCELLED, task_id=task_id)

        self._queue_cleared = True
        if self._tui:
            self._tui.update_task_queue("  (no tasks)")

    async def _reaper_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                if self._pool:
                    await self._pool.reap_idle()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("reaper loop error")

    async def _queue_refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(0.5)
            try:
                await self._refresh_task_queue()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("queue refresh error")

    async def _set_queue_project(self, project: str | None) -> None:
        self._queue_project = project
        await self._refresh_task_queue()

    async def _refresh_task_queue(self) -> None:
        if not self._store or not self._tui or not self._tui.is_running:
            return
        if self._queue_cleared:
            self._tui.update_task_queue("  (no tasks)")
            return
        project_filter = "WHERE t.project = ? " if self._queue_project else ""
        params = (self._queue_project,) if self._queue_project else ()
        query = (
            "SELECT t.id, t.project, t.status, t.kind, t.summary, "
            "t.output_tokens, t.input_tokens, "
            "t.target_ref, "
            "(SELECT COUNT(*) FROM workers w WHERE w.task_id = t.id "
            " AND w.status IN ('starting', 'running')) as active_workers "
            "FROM tasks t "
            + project_filter
            +
            "ORDER BY CASE WHEN t.status IN ('done', 'failed', 'cancelled') "
            "THEN 1 ELSE 0 END, "
            "CASE WHEN t.status NOT IN ('done', 'failed', 'cancelled') "
            "THEN t.created_at END ASC, "
            "CASE WHEN t.status IN ('done', 'failed', 'cancelled') "
            "THEN t.updated_at END DESC, t.id ASC LIMIT 30"
        )
        rows = await self._store.fetch_all(query, params)
        if not rows:
            empty_state = (
                f"  (no tasks for {self._queue_project})"
                if self._queue_project
                else "  (no tasks)"
            )
            bs_lines = self._brainstorm_queue_lines()
            if bs_lines:
                self._tui.update_task_queue(Text("\n").join([Text(empty_state), *bs_lines]))
            else:
                self._tui.update_task_queue(empty_state)
            return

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
                by_ref: dict[str, list[Any]] = {}
                for row in project_rows:
                    ref = row.get("target_ref") or "main"
                    by_ref.setdefault(ref, []).append(row)
                sorted_refs = sorted(by_ref)
                for ri, ref in enumerate(sorted_refs):
                    is_last_ref = ri == len(sorted_refs) - 1
                    branch_prefix = "└─ " if is_last_ref else "├─ "
                    lines.append(Text(f"  {branch_prefix}{ref}", style="bold", no_wrap=True))
                    gutter = "   " if is_last_ref else "│  "
                    for row in by_ref[ref]:
                        lines.append(self._render_task_line(row, indent=f"  {gutter}  "))
            else:
                for row in project_rows:
                    lines.append(self._render_task_line(row, indent="  "))
        lines.extend(self._brainstorm_queue_lines())
        self._tui.update_task_queue(Text("\n").join(lines))

    def _brainstorm_queue_lines(self) -> list[Text]:
        if not self._researcher_pool:
            return []
        sessions = self._researcher_pool.all_sessions()
        if not sessions:
            return []
        lines: list[Text] = [Text(), Text("▸ brainstorming")]
        for s in sessions:
            if s.status == BrainstormStatus.DONE:
                lines.append(Text(
                    f"  ✓ {s.project}:{s.topic}",
                    style="green", no_wrap=True,
                ))
            elif s.status == BrainstormStatus.CANCELLED:
                lines.append(Text(
                    f"  ✗ {s.project}:{s.topic}",
                    style="red", no_wrap=True,
                ))
            else:
                style = "cyan" if s.status == BrainstormStatus.RESEARCHING else "yellow"
                lines.append(Text(
                    f"  ● {s.project}:{s.topic} ({s.status.value})",
                    style=style, no_wrap=True,
                ))
        return lines

    def _render_task_line(self, row: Any, indent: str = "  ") -> Text:
        status = row["status"]
        is_terminal = status in ("done", "failed", "cancelled")
        token_count = (
            row.get("output_tokens", 0) if is_terminal
            else row.get("input_tokens", 0)
        )
        tokens = _format_tokens(token_count)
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

    async def _inbox_watcher_loop(self) -> None:
        inbox_dir = self._config.data_dir / "state" / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        while True:
            await asyncio.sleep(2)
            try:
                for path in sorted(inbox_dir.iterdir()):
                    if path.name.startswith(".") or not path.name.endswith(".json"):
                        continue
                    try:
                        content = json.loads(path.read_text(encoding="utf-8"))
                        text = content.get("text", "")
                        path.unlink()
                        if text:
                            await self._handle_input(text)
                    except Exception:
                        logger.exception("inbox watcher: failed to process %s", path.name)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("inbox watcher loop error")
