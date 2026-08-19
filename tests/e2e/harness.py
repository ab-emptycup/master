from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any, Callable

from tests.e2e.scenarios import CapturedRequest, RepoSpec, Scenario, ScriptedResponse
from tests.e2e.server import FakeOpenCodeServer

from master.db.schema import initialize
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventRecord, EventType
from master.inbox.manager import InboxManager
from master.core.entities import Answer
from master.core.enums import Role, SessionStatus
from master.sessions.acp import ACPBackend
from master.sessions.pool import SessionPool
from master.ui.renderer import StreamRenderer


class FakeOpenCodeClient:
    """Replaces OpenCodeClient, routing to FakeOpenCodeServer via HTTP."""

    def __init__(self, server_url: str, store: Store | None = None) -> None:
        self._url = server_url
        self._store = store
        self._registered: set[str] = set()

    async def start_server(self, *, cwd=None, permission=None) -> tuple[int, int]:
        return (0, 0)

    async def stop_server(self, pid: int) -> None:
        pass

    async def get_output_tokens(self, port: int, session_id: str) -> int:
        return 0

    async def create_session(self, port: int, title: str, *, model: str | None = None) -> str:
        import urllib.request
        body: dict = {"title": title}
        if model:
            parts = model.split("/", 1)
            if len(parts) == 2:
                body["model"] = {"providerID": parts[0], "id": parts[1]}
            else:
                body["model"] = {"id": model}
        data = json.dumps(body).encode()
        req = urllib.request.Request(
            f"{self._url}/session", data=data,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        result = await asyncio.to_thread(self._urlopen_json, req)
        return result["id"]

    async def _ensure_registered(self, session_id: str) -> None:
        """Lazily register session on fake server with role from DB."""
        if session_id in self._registered:
            return
        title = session_id
        if self._store:
            row = await self._store.fetch_one(
                "SELECT role FROM sessions WHERE id = ?", (session_id,),
            )
            if row:
                title = f"{row['role']} session {session_id}"
        import urllib.request
        data = json.dumps({"title": title, "id": session_id}).encode()
        req = urllib.request.Request(
            f"{self._url}/session", data=data,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        await asyncio.to_thread(self._urlopen_json, req)
        self._registered.add(session_id)

    async def send(
        self, port: int, session_id: str, prompt: str, *, system: str | None = None,
    ) -> str:
        await self._ensure_registered(session_id)
        import urllib.request
        body: dict[str, Any] = {"parts": [{"type": "text", "text": prompt}]}
        if system:
            body["system"] = system
        data = json.dumps(body).encode()
        req = urllib.request.Request(
            f"{self._url}/session/{session_id}/message", data=data,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        result = await asyncio.to_thread(self._urlopen_json, req)
        parts = result.get("parts", [])
        return "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")

    async def abort(self, port: int, session_id: str) -> None:
        pass

    async def health(self, port: int) -> bool:
        return True

    @staticmethod
    def _urlopen_json(req: "urllib.request.Request") -> dict:
        import urllib.request as ur
        with ur.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())


class TestHarness:
    def __init__(self, tmp_path: Path) -> None:
        self._tmp = tmp_path
        self._server: FakeOpenCodeServer | None = None
        self._store: Store | None = None
        self._bus: EventBus | None = None
        self._inbox: InboxManager | None = None
        self._pool: SessionPool | None = None
        self._renderer = StreamRenderer()
        self._stream_lines: list[str] = []
        self._repos: dict[str, Path] = {}

    @property
    def store(self) -> Store:
        assert self._store is not None
        return self._store

    @property
    def bus(self) -> EventBus:
        assert self._bus is not None
        return self._bus

    @property
    def inbox(self) -> InboxManager:
        assert self._inbox is not None
        return self._inbox

    @property
    def pool(self) -> SessionPool:
        assert self._pool is not None
        return self._pool

    @property
    def server(self) -> FakeOpenCodeServer:
        assert self._server is not None
        return self._server

    async def setup(self, scenario: Scenario) -> None:
        for name, spec in scenario.repos.items():
            self._repos[name] = self._create_repo(name, spec)

        self._server = FakeOpenCodeServer(mode="scripted")
        for role, responses in scenario.responses.items():
            self._server.add_scripts(role, responses)
        await self._server.start()

        db_path = self._tmp / "data" / "master.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._store = Store(db_path)
        await self._store.open()
        await initialize(self._store)

        self._bus = EventBus(self._store)
        self._bus.subscribe(self._on_event)

        client = FakeOpenCodeClient(self._server.url, self._store)
        backend = ACPBackend(client)
        self._pool = SessionPool(self._store, self._bus, backend, warmup_count=0)
        self._inbox = InboxManager(self._store, self._bus)

    async def teardown(self) -> None:
        if self._pool:
            await self._pool.shutdown()
        if self._store:
            await self._store.close()
        if self._server:
            await self._server.stop()

    async def send(self, text: str) -> None:
        await self._bus.emit(EventType.INPUT_RECEIVED, data={"text": text})

    async def answer(self, card_id: str, answers: list[Answer]) -> None:
        await self._inbox.answer(card_id, answers)

    async def wait_for(
        self, condition: Callable[[], Any], timeout: float = 30,
    ) -> None:
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            result = condition()
            if asyncio.iscoroutine(result):
                result = await result
            if result:
                return
            await asyncio.sleep(0.05)
        raise TimeoutError(f"condition not met within {timeout}s")

    def repo_path(self, name: str) -> Path:
        return self._repos[name]

    # --- Assertion helpers ---

    async def assert_task_done(self, project: str) -> None:
        row = await self._store.fetch_one(
            "SELECT * FROM tasks WHERE project = ? AND status = 'done'", (project,),
        )
        assert row is not None, f"no done task for project {project}"

    async def assert_task_failed(self, project: str) -> None:
        row = await self._store.fetch_one(
            "SELECT * FROM tasks WHERE project = ? AND status = 'failed'", (project,),
        )
        assert row is not None, f"no failed task for project {project}"

    async def assert_task_exists(self, project: str) -> None:
        row = await self._store.fetch_one(
            "SELECT * FROM tasks WHERE project = ?", (project,),
        )
        assert row is not None, f"no task for project {project}"

    def assert_file_contains(self, repo: str, path: str, content: str) -> None:
        file = self._repos[repo] / path
        assert file.exists(), f"{path} not found in {repo}"
        assert content in file.read_text(), f"{content!r} not in {path}"

    def assert_file_exists(self, repo: str, path: str) -> None:
        file = self._repos[repo] / path
        assert file.exists(), f"{path} not found in {repo}"

    async def assert_event(self, event_type: EventType, **match: Any) -> None:
        events = await self._bus.query(types=[event_type])
        assert len(events) > 0, f"no {event_type.value} events"
        if match:
            for ev in events:
                if all(ev.data.get(k) == v for k, v in match.items()):
                    return
            assert False, f"no {event_type.value} matching {match}"

    async def assert_event_sequence(self, *event_types: EventType) -> None:
        all_events = await self._bus.query()
        actual = [e.type for e in reversed(all_events)]
        idx = 0
        for et in event_types:
            found = False
            while idx < len(actual):
                if actual[idx] == et:
                    found = True
                    idx += 1
                    break
                idx += 1
            assert found, f"event {et.value} not found in sequence"

    def assert_stream(self, *fragments: str) -> None:
        combined = "\n".join(
            line.plain if hasattr(line, "plain") else str(line)
            for line in self._stream_lines
        )
        for frag in fragments:
            assert frag in combined, f"{frag!r} not in stream"

    def assert_stream_excludes(self, *fragments: str) -> None:
        combined = "\n".join(
            line.plain if hasattr(line, "plain") else str(line)
            for line in self._stream_lines
        )
        for frag in fragments:
            assert frag not in combined, f"{frag!r} should not be in stream"

    async def assert_experience(self, category: str, content_match: str) -> None:
        rows = await self._store.fetch_all(
            "SELECT * FROM experiences WHERE category = ?", (category,),
        )
        for row in rows:
            if content_match in row["content"]:
                return
        assert False, f"no experience with category={category} matching {content_match!r}"

    async def assert_learning(self, content_match: str, confirmed: bool) -> None:
        rows = await self._store.fetch_all("SELECT * FROM learnings")
        for row in rows:
            if content_match in row["content"] and bool(row["confirmed"]) == confirmed:
                return
        assert False, f"no learning matching {content_match!r} with confirmed={confirmed}"

    def assert_no_merge_commits(self, repo: str) -> None:
        result = subprocess.run(
            ["git", "log", "--merges", "--oneline"],
            cwd=self._repos[repo], capture_output=True, text=True,
        )
        assert result.stdout.strip() == "", "found merge commits"

    def assert_branches_cleaned(self, repo: str) -> None:
        result = subprocess.run(
            ["git", "branch", "--list", "m/*"],
            cwd=self._repos[repo], capture_output=True, text=True,
        )
        assert result.stdout.strip() == "", f"branches not cleaned: {result.stdout}"

    def assert_worktree_cleaned(self, repo: str) -> None:
        wt_dir = self._repos[repo] / ".worktrees"
        if wt_dir.exists():
            entries = list(wt_dir.iterdir())
            assert len(entries) == 0, f"worktrees not cleaned: {entries}"

    async def assert_inbox_empty(self) -> None:
        pending = await self._inbox.pending()
        assert len(pending) == 0, f"inbox not empty: {len(pending)} pending"

    async def assert_inbox_has(self, task_name: str, question_count: int) -> None:
        pending = await self._inbox.pending()
        for card in pending:
            if len(card.questions) == question_count:
                return
        assert False, f"no inbox card with {question_count} questions"

    # --- Internal helpers ---

    def _create_repo(self, name: str, spec: RepoSpec) -> Path:
        repo_dir = self._tmp / "repos" / name
        repo_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir,
                       capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"],
                       cwd=repo_dir, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "Test"],
                       cwd=repo_dir, capture_output=True, check=True)

        for path, content in spec.files.items():
            file = repo_dir / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content)

        subprocess.run(["git", "add", "."], cwd=repo_dir,
                       capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "initial"],
                       cwd=repo_dir, capture_output=True, check=True)

        if spec.commits:
            for msg in spec.commits:
                marker = repo_dir / f".commit-{msg[:10].replace(' ', '_')}"
                marker.write_text(msg)
                subprocess.run(["git", "add", "."], cwd=repo_dir,
                               capture_output=True, check=True)
                subprocess.run(["git", "commit", "-m", msg],
                               cwd=repo_dir, capture_output=True, check=True)

        return repo_dir

    async def _on_event(self, event: EventRecord) -> None:
        line = self._renderer.render(event)
        if line is not None:
            self._stream_lines.append(line)
