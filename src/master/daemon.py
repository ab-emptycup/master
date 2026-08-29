"""MasterDaemon — backend extracted from MasterApp, serving TUI clients over ClientServer."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any

from rich.text import Text

from master.config import MasterConfig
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
from master.protocol import card_to_dict
from master.recovery.startup import StartupRecovery
from master.roles.agent import Agent
from master.roles.agent import ProjectConfig as AgentProjectConfig
from master.roles.master import MasterRouter
from master.roles.worker import WorkerPool
from master.server import ClientConnection, ClientServer
from master.sessions.factory import create_routing_backend
from master.sessions.pool import SessionPool
from master.tasks.orchestrator import Orchestrator
from master.ui.renderer import StreamRenderer
from master.worktree.manager import WorktreeManager

logger = logging.getLogger(__name__)


class MasterDaemon:
    """Backend-only counterpart to MasterApp — pushes to ClientServer instead of a TUI."""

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
        self._client_server: ClientServer | None = None
        self._background_tasks: list[asyncio.Task] = []
        self._shutdown_event = asyncio.Event()
        self._renderer = StreamRenderer()
        self._queue_project_per_client: dict[str, str | None] = {}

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

        self._worktrees = WorktreeManager(
            self._store, self._bus, master_root=self._config.root,
        )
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
                store=self._store, bus=self._bus, storage=storage,
                projects=self._config.projects,
                data_dir=self._config.data_dir,
            )
            adapter = EagleHTTPAdapter(
                service=service, config=self._config.eagle,
                token=token, instance_id=instance_id,
                master_version="0.1.0",
                project_names=tuple(p.name for p in self._config.projects),
            )
            try:
                await adapter.start()
                self._eagle_adapter = adapter
            except OSError:
                logger.error("Eagle adapter failed to bind — continuing without Eagle")

        # Event subscriber — pushes to connected TUI clients
        self._bus.subscribe(self._on_event)

        hygiene_config = HygieneConfig()
        self._hygiene = HygieneService(
            self._store, self._bus, self._pool,
            self._worktrees, self._inbox, hygiene_config,
        )

        self._client_server = ClientServer(
            on_message=self._on_client_message,
            on_connect=self._on_client_connect,
            on_disconnect=self._on_client_disconnect,
        )
        socket_path = self._config.data_dir / "master.sock"
        await self._client_server.start(socket_path)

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
        if self._client_server:
            await self._client_server.broadcast(
                {"type": "disconnect", "reason": "daemon shutting down"},
            )
            await self._client_server.stop()
        if self._router:
            await self._router.stop_batching()
        if self._supervisor:
            await self._supervisor.stop()
        if self._pool:
            await asyncio.shield(self._pool.shutdown())
        if self._store:
            await self._store.close()

        pid_path = self._config.data_dir / "master.pid"
        if pid_path.exists():
            pid_path.unlink(missing_ok=True)

    async def run(self) -> None:
        await self.start()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.request_shutdown)
        try:
            if self._router:
                await self._router.start_batching()
            await self._start_background()
            await self._shutdown_event.wait()
        finally:
            await self.stop()

    def request_shutdown(self) -> None:
        self._shutdown_event.set()

    # --- Event routing to TUI clients ---

    async def _on_event(self, record: EventRecord) -> None:
        if not self._client_server:
            return
        rendered = self._renderer.render(record)
        if rendered is not None:
            ansi = _text_to_ansi(rendered) if isinstance(rendered, Text) else rendered
            task_id = record.data.get("task_id") if record.data else None

            def _filter(conn: ClientConnection, _task_id: str | None = task_id) -> bool:
                if _task_id and _task_id in conn.owned_task_ids:
                    return True
                if record.project:
                    if conn.projects is None:
                        return True
                    return record.project in conn.projects
                return True  # system events go to all

            await self._client_server.broadcast(
                {"type": "event", "text": ansi},
                filter_fn=_filter,
            )

        if record.type in {
            EventType.QUESTIONS_QUEUED,
            EventType.QUESTIONS_ANSWERED,
            EventType.HYGIENE_INBOX_EXPIRED,
        }:
            await self._push_inbox_cards()

    async def _push_inbox_cards(self) -> None:
        if not self._inbox or not self._client_server:
            return
        all_cards = await self._inbox.pending()
        for conn in self._client_server.clients.values():
            client_cards = [
                c for c in all_cards
                if self._card_belongs_to_client(c, conn)
            ]
            if client_cards:
                await self._client_server.send_to(
                    conn.client_id,
                    {"type": "inbox", "cards": [card_to_dict(c) for c in client_cards]},
                )

    def _card_belongs_to_client(self, card: Any, conn: ClientConnection) -> bool:
        return card.task_id in conn.owned_task_ids

    # --- Client message handling ---

    async def _on_client_message(self, client_id: str, msg: dict) -> None:
        msg_type = msg.get("type", "")
        if msg_type == "input":
            await self._handle_input(client_id, msg.get("text", ""))
        elif msg_type == "answer":
            await self._handle_answer(msg.get("card_id", ""), msg.get("answers", []))
        elif msg_type == "subscribe":
            self._handle_subscribe(client_id, msg.get("projects"))
        elif msg_type == "adopt":
            await self._handle_adopt(client_id, msg.get("task_id", "all"))
        elif msg_type == "ping":
            await self._client_server.send_to(client_id, {"type": "pong"})
        elif msg_type == "stop":
            self.request_shutdown()

    async def _on_client_connect(self, client_id: str) -> None:
        if self._store:
            count = await self._store.fetch_val(
                "SELECT COUNT(*) FROM tasks WHERE owner_client_id IS NULL "
                "AND status NOT IN ('done', 'failed', 'cancelled')"
            )
            await self._client_server.send_to(client_id, {
                "type": "ready", "orphaned_tasks": count or 0,
            })

    async def _on_client_disconnect(self, client_id: str) -> None:
        self._queue_project_per_client.pop(client_id, None)
        if self._store:
            await self._store.execute(
                "UPDATE tasks SET owner_client_id = NULL "
                "WHERE owner_client_id = ? "
                "AND status NOT IN ('done', 'failed', 'cancelled')",
                (client_id,),
            )

    def _handle_subscribe(self, client_id: str, projects: list[str] | None) -> None:
        conn = self._client_server.clients.get(client_id)
        if conn:
            conn.projects = set(projects) if projects else None
        self._queue_project_per_client[client_id] = (
            projects[0] if projects and len(projects) == 1 else None
        )

    async def _handle_adopt(self, client_id: str, task_id: str) -> None:
        if not self._store or not self._client_server:
            return
        conn = self._client_server.clients.get(client_id)
        if not conn:
            return

        if task_id == "all":
            rows = await self._store.fetch_all(
                "SELECT id FROM tasks WHERE owner_client_id IS NULL "
                "AND status NOT IN ('done', 'failed', 'cancelled')"
            )
            await self._store.execute(
                "UPDATE tasks SET owner_client_id = ? "
                "WHERE owner_client_id IS NULL "
                "AND status NOT IN ('done', 'failed', 'cancelled')",
                (client_id,),
            )
            for row in rows:
                conn.owned_task_ids.add(row["id"])
        else:
            await self._store.execute(
                "UPDATE tasks SET owner_client_id = ? WHERE id = ? AND owner_client_id IS NULL",
                (client_id, task_id),
            )
            conn.owned_task_ids.add(task_id)

    # --- Input handling (adapted from MasterApp) ---

    async def _handle_input(self, client_id: str | None, text: str) -> None:
        stripped = text.strip()
        if stripped.startswith("/"):
            await self._handle_command(client_id, stripped)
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

        conn = self._client_server.clients.get(client_id) if self._client_server else None

        for route in items:
            if route.action == RouteAction.ANSWER:
                continue
            if route.action == RouteAction.CLARIFY:
                if self._client_server and route.question:
                    await self._client_server.send_to(
                        client_id, {"type": "event", "text": f"? {route.question}"},
                    )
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
            scope_str = ",".join(task.scope) if task.scope else ""
            kind = "research" if task.scope == ("explore",) else "feature"
            await self._store.execute(
                "INSERT INTO tasks (id, project, status, summary, target_ref, scope, kind, "
                "owner_client_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (task.id, task.project, task.status.value,
                 task.summary, task.target_ref, scope_str, kind, client_id),
            )
            if conn:
                conn.owned_task_ids.add(task.id)

            branch = task.target_ref or self._project_default_branch(task.project)
            if self._bus:
                await self._bus.emit(
                    EventType.TASK_CREATED,
                    project=task.project, task_id=task.id,
                    data={"summary": task.summary, "branch": branch},
                )
            if task.target_ref:
                self._config = self._config.update_project(
                    task.project, default_branch=task.target_ref,
                )
            await self._supervisor.submit_task(task.id)

    async def _deliver_feedback(self, route: Any) -> None:
        if not route.task_id or not self._store:
            return
        row = await self._store.fetch_one(
            "SELECT status, project, summary FROM tasks WHERE id = ?",
            (route.task_id,),
        )
        if not row:
            return
        if row["status"] in ("failed", "cancelled"):
            await self._retry_task(row["project"], row["summary"], route.feedback_message)
            return
        if self._supervisor:
            await self._supervisor.send_feedback(route.task_id, route.feedback_message)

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
        await self._store.execute(
            "INSERT INTO tasks (id, project, status, summary) VALUES (?, ?, ?, ?)",
            (task.id, task.project, task.status.value, task.summary),
        )
        await self._supervisor.submit_task(task.id)

    async def _handle_answer(self, card_id: str, answers: list) -> None:
        if self._inbox:
            from master.protocol import answer_from_dict
            parsed = [answer_from_dict(a) if isinstance(a, dict) else a for a in answers]
            await self._inbox.answer(card_id, parsed)

    async def _handle_command(self, client_id: str | None, command: str) -> None:
        cmd = command.split()[0].lower()
        if cmd in ("/quit", "/exit"):
            # Disconnect is a client-local concern — nothing to do server-side
            return
        if cmd == "/stop":
            self.request_shutdown()
            return
        if cmd == "/status":
            await self._send_status(client_id)
            return
        if cmd == "/clear":
            await self._client_server.send_to(client_id, {"type": "clear_stream"})
            return
        if cmd == "/clearq":
            await self._clear_task_queue(client_id)
            return
        if cmd == "/adopt":
            parts = command.split(maxsplit=1)
            task_id = parts[1].strip() if len(parts) > 1 else "all"
            await self._handle_adopt(client_id, task_id)
            return
        if cmd == "/merge":
            await self._handle_merge(client_id, command)
            return
        if cmd == "/add":
            await self._handle_add(client_id, command)
            return
        if cmd == "/cancel":
            await self._handle_cancel(client_id, command)
            return
        if cmd == "/revert":
            await self._handle_revert(client_id, command)
            return
        if cmd == "/set":
            await self._handle_set(client_id, command)
            return
        if self._bus:
            await self._bus.emit(
                EventType.ROUTE_FAILED,
                data={"reason": f"unknown command: {cmd}"},
            )

    async def _send_status(self, client_id: str | None) -> None:
        if client_id is None or not self._store or not self._client_server:
            return
        active_tasks = await self._store.fetch_val(
            "SELECT COUNT(*) FROM tasks WHERE status NOT IN ('done', 'failed', 'cancelled')"
        )
        active_workers = await self._store.fetch_val(
            "SELECT COUNT(*) FROM workers WHERE status IN ('starting', 'running')"
        )
        num_clients = len(self._client_server.clients)
        msg = (
            f"tasks: {active_tasks or 0} active, workers: {active_workers or 0} active, "
            f"clients: {num_clients}"
        )
        await self._client_server.send_to(client_id, {"type": "event", "text": msg})

    # --- Task queue refresh (pushes per-client filtered queues) ---

    async def _queue_refresh_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(0.5)
                await self._refresh_all_queues()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("queue refresh error")

    async def _refresh_all_queues(self) -> None:
        if not self._store or not self._client_server:
            return
        clients = self._client_server.clients
        if not clients:
            return

        rows = await self._store.fetch_all(
            "SELECT t.id, t.project, t.status, t.summary, t.output_tokens, "
            "t.input_tokens, t.target_ref, t.kind, t.scope, t.owner_client_id, "
            "COUNT(CASE WHEN w.status IN ('starting', 'running') THEN 1 END) AS active_workers "
            "FROM tasks t LEFT JOIN workers w ON w.task_id = t.id "
            "WHERE t.status NOT IN ('done', 'failed', 'cancelled') "
            "GROUP BY t.id ORDER BY t.created_at"
        )
        if not rows:
            for conn in clients.values():
                await self._client_server.send_to(
                    conn.client_id, {"type": "queue", "lines": []},
                )
            return

        for conn in clients.values():
            project_filter = self._queue_project_per_client.get(conn.client_id)
            filtered = [
                r for r in rows
                if (r["owner_client_id"] == conn.client_id
                    or r["owner_client_id"] is None)
                and (project_filter is None or r["project"] == project_filter)
            ]
            lines = [self._render_task_dict(r) for r in filtered]
            await self._client_server.send_to(
                conn.client_id, {"type": "queue", "lines": lines},
            )

    def _render_task_dict(self, row: Any) -> dict:
        return {
            "id": row["id"],
            "project": row["project"],
            "status": row["status"],
            "summary": row["summary"],
            "output_tokens": row["output_tokens"],
            "input_tokens": row["input_tokens"],
            "kind": row["kind"],
            "active_workers": row["active_workers"],
            "orphaned": row["owner_client_id"] is None,
        }

    # --- Background loops ---

    async def _reaper_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(60)
                if self._pool:
                    await self._pool.reap_idle()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("reaper error")

    async def _inbox_watcher_loop(self) -> None:
        inbox_dir = self._config.data_dir / "state" / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                await asyncio.sleep(2)
                for path in sorted(inbox_dir.glob("*.json")):
                    try:
                        text = path.read_text().strip()
                        path.unlink()
                        if text:
                            data = json.loads(text)
                            input_text = (
                                data.get("text", "") if isinstance(data, dict) else str(data)
                            )
                            if input_text:
                                clients = (
                                    self._client_server.clients if self._client_server else {}
                                )
                                first_client = next(iter(clients), None)
                                await self._handle_input(first_client, input_text)
                    except Exception:
                        logger.exception("inbox file error: %s", path)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("inbox watcher error")

    # --- Helpers (from MasterApp) ---

    async def _clear_task_queue(self, client_id: str) -> None:
        if not self._store:
            return
        conn = self._client_server.clients.get(client_id) if self._client_server else None
        if not conn:
            return
        task_ids = list(conn.owned_task_ids)
        if not task_ids:
            return
        placeholders = ", ".join("?" for _ in task_ids)
        await self._store.execute(
            "UPDATE tasks SET status = 'cancelled', "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') "
            f"WHERE id IN ({placeholders}) "
            "AND status NOT IN ('done', 'failed', 'cancelled')",
            tuple(task_ids),
        )
        if self._supervisor:
            for tid in task_ids:
                with suppress(Exception):
                    await self._supervisor.cancel_task(tid)
        await self._store.execute(
            "UPDATE inbox SET status = 'expired', "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') "
            f"WHERE status = 'pending' AND task_id IN ({placeholders})",
            tuple(task_ids),
        )
        if self._bus:
            for task_id in task_ids:
                await self._bus.emit(EventType.TASK_CANCELLED, task_id=task_id)
        conn.owned_task_ids.clear()

    async def _send_event(self, client_id: str | None, text: str) -> None:
        if client_id is None:
            return  # headless input — no client to reply to; task still runs
        if self._client_server:
            await self._client_server.send_to(client_id, {"type": "event", "text": text})

    async def _handle_merge(self, client_id: str, command: str) -> None:
        parts = command.split()
        if len(parts) != 3:
            await self._send_event(client_id, "usage: /merge <source_branch> <target_branch>")
            return
        source_branch, target_branch = parts[1], parts[2]
        if not self._worktrees or not self._config.projects:
            return
        project_path = self._config.projects[0].path
        source_path = await self._worktrees.resolve_worktree(project_path, source_branch)
        if not source_path:
            await self._send_event(client_id, f"✗ no worktree found for branch {source_branch!r}")
            return
        target_path = await self._worktrees.resolve_worktree(project_path, target_branch)
        if not target_path:
            await self._send_event(client_id, f"✗ no worktree found for branch {target_branch!r}")
            return
        merge_id = f"merge-{source_branch}-{target_branch}"
        rebase_result = await self._worktrees.rebase(source_path, merge_id, onto=target_branch)
        if not rebase_result.success:
            await self._send_event(
                client_id,
                f"✗ rebase {source_branch} onto {target_branch} failed: {rebase_result.conflicts}",
            )
            return
        changed = await self._worktrees.fast_forward(target_path, source_path, merge_id)
        await self._send_event(
            client_id, f"✓ merged {source_branch} → {target_branch} ({len(changed)} files)",
        )

    async def _handle_add(self, client_id: str, command: str) -> None:
        parts = command.split(maxsplit=1)
        if len(parts) < 2:
            await self._send_event(
                client_id, "usage: /add <path>[:<branch>] or /add <project>:<branch>",
            )
            return
        raw_arg = parts[1].strip()
        target, branch = self._parse_add_arg(raw_arg)
        if self._is_path(target):
            await self._add_project(client_id, target, branch)
        else:
            await self._add_branch(client_id, target, branch)

    def _parse_add_arg(self, arg: str) -> tuple[str, str | None]:
        if ":" in arg:
            target, branch = arg.rsplit(":", 1)
            return target, branch
        return arg, None

    def _is_path(self, arg: str) -> bool:
        return "/" in arg or arg.startswith("~") or arg.startswith(".")

    async def _add_project(self, client_id: str, raw_path: str, branch: str | None) -> None:
        from master.config import ProjectConfig, detect_bootstrap, detect_project_cli
        path = Path(raw_path).expanduser().resolve()
        if not path.is_dir():
            await self._send_event(client_id, f"✗ path does not exist: {path}")
            return
        result = subprocess.run(
            ["git", "rev-parse", "--git-dir"], cwd=path, capture_output=True, text=True,
        )
        if result.returncode != 0:
            await self._send_event(client_id, f"✗ not a git repository: {path}")
            return
        name = path.name
        if self._find_project(name):
            await self._send_event(client_id, f"✗ project '{name}' already exists")
            return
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
        cli = detect_project_cli(path)
        bootstrap = detect_bootstrap(path) if not cli else None
        project = ProjectConfig(
            name=name, path=path, cli=cli, bootstrap=bootstrap,
            default_branch=branch, branches=(branch,),
        )
        self._config = self._config.add_project(project)
        symlink_dir = self._config.root / "projects" / name
        symlink_dir.mkdir(parents=True, exist_ok=True)
        symlink_path = symlink_dir / "main"
        if not symlink_path.exists():
            symlink_path.symlink_to(path)
        toml_path = self._config.root / "master.toml"
        self._config.save(toml_path)
        detail = f" (cli: {cli} worktree create --at)" if cli else ""
        await self._send_event(client_id, f"✓ added project '{name}' (branch: {branch}{detail})")

    async def _add_branch(self, client_id: str, project_name: str, branch: str | None) -> None:
        if not branch:
            await self._send_event(client_id, "usage: /add <project>:<branch>")
            return
        project = self._find_project(project_name)
        if not project:
            await self._send_event(client_id, f"✗ unknown project: {project_name}")
            return
        result = subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/heads/{branch}"],
            cwd=project.path, capture_output=True,
        )
        if result.returncode != 0:
            await self._send_event(client_id, f"✗ branch '{branch}' not found in {project.name}")
            return
        branches = project.branches
        if branch not in branches:
            branches = branches + (branch,)
        self._config = self._config.update_project(
            project.name, branches=branches, default_branch=branch,
        )
        toml_path = self._config.root / "master.toml"
        self._config.save(toml_path)
        await self._send_event(client_id, f"✓ {project.name}:{branch} — set as default branch")

    async def _handle_cancel(self, client_id: str, command: str) -> None:
        parts = command.split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else None
        task = await self._find_task(query, active_only=True)
        if not task:
            await self._send_event(client_id, "✗ no matching tasks")
            return
        await self._store.execute(
            "UPDATE tasks SET status = 'cancelled', "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (task["id"],),
        )
        if self._supervisor:
            with suppress(Exception):
                await self._supervisor.cancel_task(task["id"])
        if self._worktrees:
            with suppress(Exception):
                await self._worktrees.cleanup(task["id"])
        if self._bus:
            await self._bus.emit(EventType.TASK_CANCELLED, task_id=task["id"])

    async def _handle_revert(self, client_id: str, command: str) -> None:
        parts = command.split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else None
        task = await self._find_task(query, done_only=True)
        if not task:
            await self._send_event(client_id, "✗ no matching tasks")
            return
        await self._send_event(client_id, "✗ /revert not yet implemented in daemon mode")

    async def _handle_set(self, client_id: str, command: str) -> None:
        parts = command.split(maxsplit=2)
        if len(parts) < 3:
            await self._send_event(client_id, "usage: /set <project>.<field> <value>")
            return
        key, value = parts[1], parts[2]
        if "." not in key:
            await self._send_event(client_id, f"✗ expected <project>.<field>, got: {key}")
            return
        project_name, field_name = key.split(".", 1)
        project = self._find_project(project_name)
        if not project:
            await self._send_event(client_id, f"✗ unknown project: {project_name}")
            return
        if field_name not in ("bootstrap", "cli"):
            await self._send_event(client_id, f"✗ unknown field: {field_name}")
            return
        self._config = self._config.update_project(project.name, **{field_name: value})
        toml_path = self._config.root / "master.toml"
        self._config.save(toml_path)
        await self._send_event(client_id, f"✓ {project.name}.{field_name} = {value}")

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
            return dict(row) if row else None

        row = await self._store.fetch_one(
            f"SELECT * FROM tasks WHERE id = ? AND {status_filter}", (query,),
        )
        if row:
            return dict(row)
        if query.isdigit():
            idx = int(query) - 1
            rows = await self._store.fetch_all(
                f"SELECT * FROM tasks WHERE {status_filter} ORDER BY created_at",
            )
            if 0 <= idx < len(rows):
                return dict(rows[idx])
        rows = await self._store.fetch_all(
            f"SELECT * FROM tasks WHERE {status_filter} AND "
            "LOWER(summary) LIKE ? ORDER BY created_at DESC",
            (f"%{query.lower()}%",),
        )
        if len(rows) == 1:
            return dict(rows[0])
        return None

    def _find_project(self, name: str) -> Any:
        for p in self._config.projects:
            if p.name == name:
                return p
        return None

    def _project_default_branch(self, project_name: str) -> str:
        try:
            p = self._config.project(project_name)
            return p.default_branch or "main"
        except KeyError:
            return "main"

    def _make_planner(self, project_name: str) -> Agent:
        project_cfg = self._find_project(project_name)
        if not project_cfg:
            raise ValueError(f"unknown project: {project_name!r}")
        planner_cfg = AgentProjectConfig(
            name=project_cfg.name, path=project_cfg.path,
            aliases=project_cfg.aliases, max_workers=project_cfg.max_workers,
            cli=project_cfg.cli, bootstrap=project_cfg.bootstrap,
        )
        return Agent(
            self._store, self._bus,
            worktrees=self._worktrees, inbox=self._inbox,
            project=planner_cfg,
            backend=self._config.backends.for_role("planner"),
            model=self._config.models.planner,
            pool=self._pool, workers=self._workers,
        )


def _text_to_ansi(text: Text) -> str:
    from io import StringIO

    from rich.console import Console
    console = Console(file=StringIO(), force_terminal=True, width=200, no_color=False)
    console.print(text, end="")
    return console.file.getvalue()


def write_pid_file(data_dir: Path) -> None:
    pid_path = data_dir / "master.pid"
    tmp = pid_path.with_suffix(".tmp")
    tmp.write_text(str(os.getpid()))
    tmp.replace(pid_path)


def read_pid_file(data_dir: Path) -> int | None:
    pid_path = data_dir / "master.pid"
    if not pid_path.exists():
        return None
    try:
        return int(pid_path.read_text().strip())
    except (ValueError, OSError):
        return None


def is_daemon_alive(data_dir: Path) -> bool:
    pid = read_pid_file(data_dir)
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
