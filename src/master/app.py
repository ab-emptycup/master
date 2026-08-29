from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any

from rich.text import Text

from master.cli.socket import LiveServer
from master.config import MasterConfig, ProjectConfig
from master.core.entities import Task, make_task_id
from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventRecord, EventType
from master.hygiene.policy import HygieneConfig
from master.hygiene.service import HygieneService
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceRecorder
from master.intelligence.learnings import LearningExtractor
from master.recovery.startup import StartupRecovery
from master.roles.agent import Agent
from master.roles.agent import ProjectConfig as AgentProjectConfig
from master.roles.master import MasterRouter
from master.roles.worker import WorkerPool
from master.sessions.factory import create_routing_backend
from master.sessions.pool import SessionPool
from master.tasks.orchestrator import Orchestrator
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
        self._worktrees: WorktreeManager | None = None
        self._workers: WorkerPool | None = None
        self._experiences: ExperienceRecorder | None = None
        self._learnings: LearningExtractor | None = None
        self._hygiene: HygieneService | None = None
        self._supervisor: Orchestrator | None = None
        self._eagle_adapter: Any | None = None
        self._tui: MasterTUI | None = None
        self._live_server: LiveServer | None = None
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

        self._worktrees = WorktreeManager(self._store, self._bus, master_root=self._config.root)
        self._workers = WorkerPool(
            self._store, self._bus, self._pool, model=self._config.models.worker,
        )
        self._inbox = InboxManager(self._store, self._bus)
        self._experiences = ExperienceRecorder(self._store, self._bus)

        self._learnings = LearningExtractor(
            self._store, self._bus, self._inbox, self._experiences,
        )

        self._router = MasterRouter(
            self._store, self._bus,
            projects=self._config.projects,
            batch_window=self._config.batch_window,
            model=self._config.models.router,
            worktrees=self._worktrees,
            backend=self._config.backends.for_role("master"),
        )

        recovery = StartupRecovery(
            self._store, self._bus, self._pool, self._worktrees,
        )
        actions = await recovery.scan()
        if actions:
            await recovery.apply(actions)

        self._supervisor = Orchestrator(
            self._store, self._bus, self._make_planner,
        )
        await self._supervisor.start()

        if self._config.eagle.enabled:
            from master.eagle.http import EagleHTTPAdapter, ensure_credentials
            from master.eagle.reconciliation import reconcile_artifacts
            from master.eagle.service import EagleIngressService
            from master.eagle.storage import ArtifactStorage

            storage = ArtifactStorage(self._config.data_dir)
            await storage.ensure_dirs()
            await reconcile_artifacts(self._store, storage)

            token, instance_id = await ensure_credentials(self._config.data_dir)
            service = EagleIngressService(
                store=self._store,
                bus=self._bus,
                storage=storage,
                projects=self._config.projects,
                data_dir=self._config.data_dir,
            )
            adapter = EagleHTTPAdapter(
                service=service,
                config=self._config.eagle,
                token=token,
                instance_id=instance_id,
                master_version="0.1.0",
                project_names=tuple(p.name for p in self._config.projects),
            )
            try:
                await adapter.start()
                self._eagle_adapter = adapter
            except OSError:
                logger.error("Eagle adapter failed to bind — continuing without Eagle")

        try:
            import subprocess as _sp
            _head = _sp.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=self._config.root, capture_output=True, text=True,
            )
            _version = _head.stdout.strip() if _head.returncode == 0 else "unknown"
        except Exception:
            _version = "unknown"

        renderer = StreamRenderer()
        self._tui = MasterTUI(
            on_input=self._handle_input,
            on_answer=self._handle_answer,
            projects=tuple(project.name for project in self._config.projects),
            on_queue_project=self._set_queue_project,
            version=_version,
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
        if self._eagle_adapter:
            await self._eagle_adapter.stop()
        if self._live_server:
            await self._live_server.stop()
        if self._router:
            await self._router.stop_batching()
        if self._supervisor:
            await self._supervisor.stop()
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

        from master.core.enums import RouteAction, TaskStatus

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


            if not self._find_project(route.project):
                continue

            task = Task(
                id=make_task_id(route.summary),
                project=route.project,
                status=TaskStatus.QUEUED,
                summary=route.summary,
                scope=route.scope,
                target_ref=route.target_ref,
            )
            self._queue_cleared = False
            scope_str = ",".join(task.scope) if task.scope else ""
            kind = "research" if task.scope == ("explore",) else "feature"
            await self._store.execute(
                "INSERT INTO tasks (id, project, status, summary, target_ref, scope, kind) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task.id, task.project, task.status.value,
                 task.summary, task.target_ref, scope_str, kind),
            )
            branch = task.target_ref or self._project_default_branch(task.project)
            if self._bus:
                await self._bus.emit(
                    EventType.TASK_CREATED,
                    project=task.project, task_id=task.id,
                    data={"summary": task.summary, "branch": branch},
                )
            # Update project default_branch to last-used
            if task.target_ref:
                self._config = self._config.update_project(
                    task.project, default_branch=task.target_ref,
                )
            await self._supervisor.submit_task(task.id)

    async def _deliver_feedback(self, route) -> None:
        if not route.task_id or not self._store:
            return
        row = await self._store.fetch_one(
            "SELECT status, project, summary FROM tasks WHERE id = ?",
            (route.task_id,),
        )
        if not row:
            logger.warning("feedback for task %s: task not found", route.task_id)
            return

        if row["status"] in ("failed", "cancelled"):
            await self._retry_task(row["project"], row["summary"], route.feedback_message)
            return

        if self._supervisor:
            await self._supervisor.send_feedback(route.task_id, route.feedback_message)
            return
        logger.warning("feedback for task %s: no orchestrator", route.task_id)

    async def _retry_task(self, project: str, original_summary: str, feedback: str) -> None:
        from master.core.enums import TaskStatus

        if not self._find_project(project):
            return

        summary = f"{original_summary} ({feedback})" if feedback else original_summary
        task = Task(
            id=make_task_id(summary),
            project=project,
            status=TaskStatus.QUEUED,
            summary=summary,
        )
        self._queue_cleared = False
        await self._store.execute(
            "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
            (task.id, task.project, task.status.value, task.summary),
        )
        await self._supervisor.submit_task(task.id)

    async def _handle_answer(self, card_id: str, answers: list) -> None:
        if self._inbox:
            await self._inbox.answer(card_id, answers)

    def _find_project(self, name: str) -> Any:
        for p in self._config.projects:
            if p.name == name:
                return p
        return None

    def _make_planner(self, project_name: str) -> Planner:
        project_cfg = self._find_project(project_name)
        if not project_cfg:
            raise ValueError(f"unknown project: {project_name!r}")
        planner_cfg = AgentProjectConfig(
            name=project_cfg.name,
            path=project_cfg.path,
            aliases=project_cfg.aliases,
            max_workers=project_cfg.max_workers,
            cli=project_cfg.cli,
            bootstrap=project_cfg.bootstrap,
        )
        return Agent(
            self._store, self._bus,
            worktrees=self._worktrees, inbox=self._inbox,
            project=planner_cfg,
            backend=self._config.backends.for_role("planner"),
            model=self._config.models.planner,
            pool=self._pool, workers=self._workers,
        )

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
        if cmd == "/merge":
            await self._handle_merge(command)
            return
        if cmd == "/add":
            await self._handle_add(command)
            return
        if cmd == "/cancel":
            await self._handle_cancel(command)
            return
        if cmd == "/revert":
            await self._handle_revert(command)
            return
        if cmd == "/set":
            await self._handle_set(command)
            return
        if self._bus:
            await self._bus.emit(
                EventType.ROUTE_FAILED,
                data={"reason": f"unknown command: {cmd}"},
            )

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

        if self._supervisor:
            await self._supervisor.cancel_all()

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

    def _project_default_branch(self, project_name: str) -> str:
        try:
            p = self._config.project(project_name)
            return p.default_branch or "main"
        except KeyError:
            return "main"

    def _parse_add_arg(self, arg: str) -> tuple[str, str | None]:
        """Parse '/add' argument into (target, branch). Branch is after last ':'."""
        if ":" in arg:
            target, branch = arg.rsplit(":", 1)
            return target, branch
        return arg, None

    def _is_path(self, arg: str) -> bool:
        return "/" in arg or arg.startswith("~") or arg.startswith(".")

    async def _handle_add(self, command: str) -> None:
        parts = command.split(maxsplit=1)
        if len(parts) < 2:
            if self._tui:
                self._tui.add_event(
                    None, "usage: /add <path>[:<branch>] or /add <project>:<branch>",
                )
            return
        raw_arg = parts[1].strip()
        target, branch = self._parse_add_arg(raw_arg)

        if self._is_path(target):
            await self._add_project(target, branch)
        else:
            await self._add_branch(target, branch)

    async def _add_project(self, raw_path: str, branch: str | None) -> None:
        path = Path(raw_path).expanduser().resolve()
        if not path.is_dir():
            if self._tui:
                self._tui.add_event(None, f"✗ path does not exist: {path}")
            return
        # Validate it's a git repo
        result = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=path, capture_output=True, text=True,
        )
        if result.returncode != 0:
            if self._tui:
                self._tui.add_event(None, f"✗ not a git repository: {path}")
            return

        name = path.name
        if self._find_project(name):
            if self._tui:
                self._tui.add_event(None, f"✗ project '{name}' already exists")
            return

        # Detect default branch if not provided
        if not branch:
            for candidate in ("main", "master"):
                check = subprocess.run(
                    ["git", "rev-parse", "--verify", f"refs/heads/{candidate}"],
                    cwd=path, capture_output=True,
                )
                if check.returncode == 0:
                    branch = candidate
                    break
            if not branch:
                branch = "main"

        # Auto-detect project CLI and bootstrap
        from master.config import detect_project_cli, detect_bootstrap
        cli = detect_project_cli(path)
        bootstrap = detect_bootstrap(path)

        project = ProjectConfig(
            name=name, path=path,
            cli=cli, bootstrap=bootstrap,
            default_branch=branch, branches=(branch,),
        )
        self._config = self._config.add_project(project)

        # Create symlink: projects/<name>/main -> actual checkout
        symlink_dir = self._config.root / "projects" / name
        symlink_dir.mkdir(parents=True, exist_ok=True)
        symlink_path = symlink_dir / "main"
        if not symlink_path.exists():
            symlink_path.symlink_to(path)

        # Persist
        toml_path = self._config.root / "master.toml"
        self._config.save(toml_path)

        details = []
        if cli:
            details.append(f"cli: {cli}")
        if bootstrap:
            details.append("bootstrap: auto-detected")
        detail_str = f" ({', '.join(details)})" if details else ""

        if self._tui:
            self._tui.add_event(
                None, f"✓ added project '{name}' (branch: {branch}{detail_str})",
            )

    async def _add_branch(self, project_name: str, branch: str | None) -> None:
        if not branch:
            if self._tui:
                self._tui.add_event(None, "usage: /add <project>:<branch>")
            return
        project = self._find_project(project_name)
        if not project:
            if self._tui:
                self._tui.add_event(None, f"✗ unknown project: {project_name}")
            return
        # Validate branch exists
        result = subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/heads/{branch}"],
            cwd=project.path, capture_output=True,
        )
        if result.returncode != 0:
            if self._tui:
                self._tui.add_event(None, f"✗ branch '{branch}' not found in {project.name}")
            return

        branches = project.branches
        if branch not in branches:
            branches = branches + (branch,)
        self._config = self._config.update_project(
            project.name, branches=branches, default_branch=branch,
        )
        toml_path = self._config.root / "master.toml"
        self._config.save(toml_path)

        if self._tui:
            self._tui.add_event(None, f"✓ {project.name}:{branch} — set as default branch")

    async def _handle_set(self, command: str) -> None:
        """Handle /set <project>.<field> <value>."""
        parts = command.split(maxsplit=2)
        if len(parts) < 3:
            if self._tui:
                self._tui.add_event(
                    None,
                    "usage: /set <project>.<field> <value>"
                    "  (fields: bootstrap, cli)",
                )
            return
        key, value = parts[1], parts[2]
        if "." not in key:
            if self._tui:
                self._tui.add_event(None, f"✗ expected <project>.<field>, got: {key}")
            return
        project_name, field_name = key.split(".", 1)
        project = self._find_project(project_name)
        if not project:
            if self._tui:
                self._tui.add_event(None, f"✗ unknown project: {project_name}")
            return
        if field_name not in ("bootstrap", "cli"):
            if self._tui:
                self._tui.add_event(None, f"✗ unknown field: {field_name}")
            return
        self._config = self._config.update_project(
            project.name, **{field_name: value},
        )
        toml_path = self._config.root / "master.toml"
        self._config.save(toml_path)
        if self._tui:
            self._tui.add_event(
                None, f"✓ {project.name}.{field_name} = {value}",
            )

    async def _handle_cancel(self, command: str) -> None:
        parts = command.split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else None
        task = await self._find_task(query, active_only=True)
        if not task:
            return
        await self._confirm_and_act(
            f'Cancel "{task["summary"]}"?',
            task["id"],
            self._do_cancel,
        )

    async def _handle_revert(self, command: str) -> None:
        parts = command.split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else None
        task = await self._find_task(query, done_only=True)
        if not task:
            return
        await self._confirm_and_act(
            f'Revert "{task["summary"]}"?',
            task["id"],
            self._do_revert,
        )

    async def _find_task(
        self, query: str | None, *, active_only: bool = False, done_only: bool = False,
    ) -> dict | None:
        if not self._store:
            return None
        if done_only:
            status_filter = "status = 'done'"
            order = "updated_at DESC"
        elif active_only:
            status_filter = "status NOT IN ('done', 'failed', 'cancelled')"
            order = "created_at DESC"
        else:
            order = "created_at DESC"
            status_filter = "1=1"

        if query is None:
            row = await self._store.fetch_one(
                f"SELECT * FROM tasks WHERE {status_filter} ORDER BY {order} LIMIT 1",
            )
            if not row:
                if self._tui:
                    self._tui.add_event(None, "✗ no matching tasks")
                return None
            return dict(row)

        # Try exact ID match
        row = await self._store.fetch_one(
            f"SELECT * FROM tasks WHERE id = ? AND {status_filter}", (query,),
        )
        if row:
            return dict(row)

        # Try queue position (1-indexed)
        if query.isdigit():
            idx = int(query) - 1
            rows = await self._store.fetch_all(
                f"SELECT * FROM tasks WHERE {status_filter} ORDER BY created_at",
            )
            if 0 <= idx < len(rows):
                return dict(rows[idx])

        # Fuzzy title match
        rows = await self._store.fetch_all(
            f"SELECT * FROM tasks WHERE {status_filter} AND "
            "LOWER(summary) LIKE ? ORDER BY created_at DESC",
            (f"%{query.lower()}%",),
        )
        if len(rows) == 1:
            return dict(rows[0])
        if len(rows) > 1:
            if self._tui:
                matches = ", ".join(f'"{r["summary"]}"' for r in rows[:5])
                self._tui.add_event(None, f"✗ ambiguous — matches: {matches}")
            return None

        if self._tui:
            self._tui.add_event(None, f"✗ no task matching: {query}")
        return None

    async def _confirm_and_act(self, prompt: str, task_id: str, action) -> None:
        if not self._inbox:
            return
        from master.core.entities import Question
        card_id = await self._inbox.create_card(
            task_id=task_id,
            questions=[Question(text=prompt, options=["Yes", "No"])],
            source_type="control",
        )
        asyncio.create_task(self._await_confirmation(card_id, task_id, action))

    async def _await_confirmation(self, card_id: str, task_id: str, action) -> None:
        try:
            answers = await self._inbox.wait_for_answer(card_id, timeout=120)
            if answers and str(answers[0]).lower() in ("yes", "y", "0"):
                await action(task_id)
        except TimeoutError:
            if self._tui:
                self._tui.add_event(None, "✗ confirmation timed out")
        except Exception:
            logger.exception("confirmation handler error")

    async def _do_cancel(self, task_id: str) -> None:
        await self._store.execute(
            "UPDATE tasks SET status = 'cancelled', "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') "
            "WHERE id = ?",
            (task_id,),
        )
        if self._supervisor:
            await self._supervisor.cancel_task(task_id)
        if self._worktrees:
            await self._worktrees.cleanup(task_id)
        if self._bus:
            await self._bus.emit(EventType.TASK_CANCELLED, task_id=task_id)
        if self._tui:
            self._tui.add_event(None, f"✓ cancelled task {task_id}")

    async def _do_revert(self, task_id: str) -> None:
        row = await self._store.fetch_one(
            "SELECT project, target_ref FROM tasks WHERE id = ?", (task_id,),
        )
        if not row:
            return
        project = self._find_project(row["project"])
        if not project:
            return

        # Find the merge commit for this task's branch
        branch_pattern = f"m/{task_id}/"
        try:
            from master.worktree.manager import run_git
            log_output = await run_git(
                "log", "--oneline", "--all", "--grep", branch_pattern,
                cwd=project.path,
            )
            if not log_output.strip():
                if self._tui:
                    self._tui.add_event(None, f"✗ no merge commits found for task {task_id}")
                return
            # Get the first (most recent) merge commit hash
            commit_hash = log_output.strip().splitlines()[0].split()[0]
            await run_git("revert", "--no-edit", commit_hash, cwd=project.path)
            if self._tui:
                self._tui.add_event(None, f"✓ reverted {commit_hash} for task {task_id}")
        except RuntimeError as exc:
            if self._tui:
                self._tui.add_event(None, f"✗ revert failed: {exc}")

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
        # Only show active tasks — completed/failed/cancelled are history
        conditions = ["t.status NOT IN ('done', 'failed', 'cancelled')"]
        params: tuple = ()
        if self._queue_project:
            conditions.append("t.project = ?")
            params = (self._queue_project,)
        where = "WHERE " + " AND ".join(conditions)
        query = (
            "SELECT t.id, t.project, t.status, t.summary, "
            "t.output_tokens, t.input_tokens, "
            "t.target_ref, t.kind, t.scope, "
            "(SELECT COUNT(*) FROM workers w WHERE w.task_id = t.id "
            " AND w.status IN ('starting', 'running')) as active_workers "
            f"FROM tasks t {where} "
            "ORDER BY t.created_at ASC LIMIT 30"
        )
        rows = await self._store.fetch_all(query, params)
        if not rows:
            empty_state = (
                f"  (no tasks for {self._queue_project})"
                if self._queue_project
                else "  (no tasks)"
            )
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
        self._tui.update_task_queue(Text("\n").join(lines))

    def _render_task_line(self, row: Any, indent: str = "  ") -> Text:
        status = row["status"]
        kind = row.get("kind") or "feature"
        is_terminal = status in ("done", "failed", "cancelled")
        token_count = (
            row.get("output_tokens", 0) if is_terminal
            else row.get("input_tokens", 0)
        )
        tokens = _format_tokens(token_count)
        summary = row["summary"]
        kind_icon = {"research": "🔍", "bug": "🐛", "chore": "🔧"}.get(kind, "☐")
        if status in ("done", "failed", "cancelled"):
            icon = "✓" if status == "done" else "✗"
            label = f"{indent}{icon} {summary}{tokens}"
        else:
            workers = f" [{row['active_workers']}w]" if row["active_workers"] else ""
            label = f"{indent}{kind_icon} {summary}{workers}{tokens}"
        style = _TASK_STATUS_STYLES.get(status, "dim")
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
