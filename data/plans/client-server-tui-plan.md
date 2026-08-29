# Client/Server TUI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Split the master orchestrator into a background daemon and lightweight TUI clients so multiple terminals can connect simultaneously.

**Architecture:** The existing `MasterApp` splits into `MasterDaemon` (backend, runs as a forked daemon) and `TUIClient` (connects to daemon via Unix socket). The daemon pushes events/queue/inbox to connected clients using server-side filtering. Each TUI owns its tasks; disconnecting orphans them for adoption by another TUI.

**Tech Stack:** Python 3.11, asyncio, Unix domain sockets, newline-delimited JSON protocol, Textual (TUI unchanged), Rich (ANSI serialization for rendered text).

**Spec:** `data/plans/client-server-tui.md`

## Global Constraints

- All new dataclasses use `frozen=True, slots=True` (project convention)
- Enums use `StrEnum` (project convention)
- Atomic file writes for PID file (write-temp, `os.replace`)
- Tests: `pytest` + `pytest-asyncio`, mock external deps, no network calls
- DB migrations use the existing `_MIGRATIONS` dict pattern in `schema.py`

---

### Task 1: Protocol message types and entity serialization

**Files:**
- Create: `src/master/protocol.py`
- Modify: `src/master/core/entities.py`
- Test: `tests/test_protocol.py`

**Interfaces:**
- Consumes: `CompoundCard`, `Question`, `Answer` from `core/entities.py`
- Produces: `ClientMessage`, `ServerMessage` unions; `question_to_dict()`, `question_from_dict()`, `answer_to_dict()`, `answer_from_dict()`, `card_to_dict()`, `card_from_dict()`; `encode_message()`, `decode_message()`

- [ ] **Step 1: Write failing tests for entity serialization**

```python
# tests/test_protocol.py
from __future__ import annotations

import json

import pytest

from master.core.entities import Answer, CompoundCard, Question


def test_question_round_trip():
    q = Question(
        text="Pick one",
        options=("a", "b"),
        descriptions=("desc a",),
        recommended=0,
        multi_select=False,
        followups={0: ("follow up",)},
        label="Pick",
    )
    from master.protocol import question_to_dict, question_from_dict
    d = question_to_dict(q)
    assert isinstance(d, dict)
    assert d["text"] == "Pick one"
    assert d["options"] == ["a", "b"]
    q2 = question_from_dict(d)
    assert q2 == q


def test_answer_round_trip():
    a = Answer(question_index=0, selected_option=1, selected_options=(1, 2), clarification="note")
    from master.protocol import answer_to_dict, answer_from_dict
    d = answer_to_dict(a)
    a2 = answer_from_dict(d)
    assert a2 == a


def test_card_round_trip():
    card = CompoundCard(
        id="abc123",
        task_id="task-1",
        questions=(Question(text="Q?", options=("yes", "no")),),
        context="some context",
    )
    from master.protocol import card_to_dict, card_from_dict
    d = card_to_dict(card)
    card2 = card_from_dict(d)
    assert card2.id == card.id
    assert card2.questions == card.questions
    assert card2.context == card.context
```

- [ ] **Step 2: Run tests to verify they fail**

```bash
pytest tests/test_protocol.py -v
```
Expected: FAIL with `ImportError` — `master.protocol` does not exist.

- [ ] **Step 3: Implement entity serialization functions**

```python
# src/master/protocol.py
from __future__ import annotations

from master.core.entities import Answer, CompoundCard, Question
from master.core.enums import InboxStatus


def question_to_dict(q: Question) -> dict:
    d: dict = {"text": q.text, "options": list(q.options)}
    if q.descriptions:
        d["descriptions"] = list(q.descriptions)
    if q.recommended != -1:
        d["recommended"] = q.recommended
    if q.multi_select:
        d["multi_select"] = True
    if q.followups:
        d["followups"] = {str(k): list(v) for k, v in q.followups.items()}
    if q.label:
        d["label"] = q.label
    return d


def question_from_dict(d: dict) -> Question:
    followups = {}
    for k, v in d.get("followups", {}).items():
        followups[int(k)] = tuple(v)
    return Question(
        text=d["text"],
        options=tuple(d["options"]),
        descriptions=tuple(d.get("descriptions", ())),
        recommended=d.get("recommended", -1),
        multi_select=d.get("multi_select", False),
        followups=followups,
        label=d.get("label", ""),
    )


def answer_to_dict(a: Answer) -> dict:
    d: dict = {"question_index": a.question_index}
    if a.selected_option is not None:
        d["selected_option"] = a.selected_option
    if a.selected_options:
        d["selected_options"] = list(a.selected_options)
    if a.clarification:
        d["clarification"] = a.clarification
    return d


def answer_from_dict(d: dict) -> Answer:
    return Answer(
        question_index=d["question_index"],
        selected_option=d.get("selected_option"),
        selected_options=tuple(d.get("selected_options", ())),
        clarification=d.get("clarification", ""),
    )


def card_to_dict(card: CompoundCard) -> dict:
    return {
        "id": card.id,
        "task_id": card.task_id,
        "questions": [question_to_dict(q) for q in card.questions],
        "answers": [answer_to_dict(a) for a in card.answers],
        "status": card.status.value if hasattr(card.status, "value") else card.status,
        "context": card.context,
        "source_type": card.source_type,
        "session_id": card.session_id,
    }


def card_from_dict(d: dict) -> CompoundCard:
    return CompoundCard(
        id=d["id"],
        task_id=d["task_id"],
        questions=tuple(question_from_dict(q) for q in d["questions"]),
        answers=tuple(answer_from_dict(a) for a in d.get("answers", [])),
        status=InboxStatus(d.get("status", "pending")),
        context=d.get("context", ""),
        source_type=d.get("source_type", "task"),
        session_id=d.get("session_id"),
    )
```

- [ ] **Step 4: Run tests to verify they pass**

```bash
pytest tests/test_protocol.py -v
```
Expected: PASS

- [ ] **Step 5: Write failing tests for message encoding**

```python
# Append to tests/test_protocol.py

def test_encode_client_input_message():
    from master.protocol import encode_message, decode_message
    msg = {"type": "input", "text": "fix the bug"}
    line = encode_message(msg)
    assert line.endswith(b"\n")
    assert b"\n" not in line[:-1]
    decoded = decode_message(line)
    assert decoded == msg


def test_encode_server_event_message():
    from master.protocol import encode_message, decode_message
    msg = {"type": "event", "text": "\x1b[32m✓ done\x1b[0m"}
    line = encode_message(msg)
    decoded = decode_message(line)
    assert decoded["text"] == "\x1b[32m✓ done\x1b[0m"


def test_decode_invalid_json():
    from master.protocol import decode_message
    assert decode_message(b"not json\n") is None


def test_encode_server_inbox_message():
    from master.protocol import encode_message, decode_message, card_to_dict
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(Question(text="Q?", options=("a",)),),
    )
    msg = {"type": "inbox", "cards": [card_to_dict(card)]}
    line = encode_message(msg)
    decoded = decode_message(line)
    assert decoded["type"] == "inbox"
    assert len(decoded["cards"]) == 1
```

- [ ] **Step 6: Implement encode/decode**

```python
# Append to src/master/protocol.py
import json


def encode_message(msg: dict) -> bytes:
    return json.dumps(msg, separators=(",", ":")).encode() + b"\n"


def decode_message(data: bytes) -> dict | None:
    try:
        return json.loads(data.strip())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
```

- [ ] **Step 7: Run all protocol tests**

```bash
pytest tests/test_protocol.py -v
```
Expected: all PASS

- [ ] **Step 8: Commit**

```bash
git add src/master/protocol.py tests/test_protocol.py
git commit -m "feat: protocol message types and entity serialization"
```

---

### Task 2: ClientServer — persistent connection manager

**Files:**
- Create: `src/master/server.py`
- Test: `tests/test_server.py`

**Interfaces:**
- Consumes: `encode_message()`, `decode_message()` from `master.protocol`
- Produces: `ClientConnection` dataclass, `ClientServer` class with methods:
  - `start(socket_path: Path)` — bind Unix socket
  - `stop()` — close all connections, unlink socket
  - `send_to(client_id: str, msg: dict)` — send to one client
  - `broadcast(msg: dict, *, filter_fn: Callable | None)` — send to matching clients
  - `on_message: Callable[[str, dict], Awaitable[None]]` — callback for incoming messages
  - `on_connect: Callable[[str], Awaitable[None]]` — callback for new client
  - `on_disconnect: Callable[[str], Awaitable[None]]` — callback for lost client
  - `clients` property — dict of connected `ClientConnection`s
  - `handle_legacy(command: str, request: dict) -> dict` — short-lived request/response for `master send` etc.

- [ ] **Step 1: Write failing tests**

```python
# tests/test_server.py
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from master.protocol import decode_message, encode_message
from master.server import ClientConnection, ClientServer


@pytest.fixture
def socket_path(tmp_path: Path) -> Path:
    return tmp_path / "test.sock"


@pytest.mark.asyncio
async def test_client_connects_and_receives_hello(socket_path: Path):
    messages_received: list[tuple[str, dict]] = []

    async def on_message(client_id: str, msg: dict) -> None:
        messages_received.append((client_id, msg))

    server = ClientServer(on_message=on_message)
    await server.start(socket_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        hello_line = await asyncio.wait_for(reader.readline(), timeout=2)
        hello = decode_message(hello_line)
        assert hello is not None
        assert hello["type"] == "hello"
        assert "client_id" in hello
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_server_receives_client_messages(socket_path: Path):
    messages_received: list[tuple[str, dict]] = []

    async def on_message(client_id: str, msg: dict) -> None:
        messages_received.append((client_id, msg))

    server = ClientServer(on_message=on_message)
    await server.start(socket_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        await reader.readline()  # consume hello
        writer.write(encode_message({"type": "input", "text": "hello"}))
        await writer.drain()
        await asyncio.sleep(0.1)
        assert len(messages_received) == 1
        assert messages_received[0][1]["type"] == "input"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_send_to_client(socket_path: Path):
    server = ClientServer(on_message=AsyncMock())
    await server.start(socket_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        hello_line = await reader.readline()
        hello = decode_message(hello_line)
        client_id = hello["client_id"]

        await server.send_to(client_id, {"type": "event", "text": "hi"})
        line = await asyncio.wait_for(reader.readline(), timeout=2)
        msg = decode_message(line)
        assert msg["type"] == "event"
        assert msg["text"] == "hi"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_broadcast_with_filter(socket_path: Path):
    server = ClientServer(on_message=AsyncMock())
    await server.start(socket_path)
    try:
        # Connect two clients
        r1, w1 = await asyncio.open_unix_connection(str(socket_path))
        h1 = decode_message(await r1.readline())
        r2, w2 = await asyncio.open_unix_connection(str(socket_path))
        h2 = decode_message(await r2.readline())

        # Broadcast only to first client
        await server.broadcast(
            {"type": "event", "text": "filtered"},
            filter_fn=lambda c: c.client_id == h1["client_id"],
        )
        line1 = await asyncio.wait_for(r1.readline(), timeout=2)
        assert decode_message(line1)["text"] == "filtered"

        # Second client should not receive
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(r2.readline(), timeout=0.2)

        w1.close(); await w1.wait_closed()
        w2.close(); await w2.wait_closed()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_disconnect_callback(socket_path: Path):
    disconnected: list[str] = []

    async def on_disconnect(client_id: str) -> None:
        disconnected.append(client_id)

    server = ClientServer(on_message=AsyncMock(), on_disconnect=on_disconnect)
    await server.start(socket_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        hello = decode_message(await reader.readline())
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.2)
        assert hello["client_id"] in disconnected
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_legacy_request_response(socket_path: Path):
    """Short-lived connections (master send) get request/response, not persistent."""
    server = ClientServer(on_message=AsyncMock())
    await server.start(socket_path)
    try:
        reader, writer = await asyncio.open_unix_connection(str(socket_path))
        # Legacy protocol: send {"command": ...} (has "command" key, not "type")
        writer.write(encode_message({"command": "status"}))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=2)
        resp = decode_message(line)
        assert resp["status"] == "ok"
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()


from unittest.mock import AsyncMock
```

- [ ] **Step 2: Run tests to verify they fail**

```bash
pytest tests/test_server.py -v
```
Expected: FAIL with `ImportError`

- [ ] **Step 3: Implement ClientServer**

```python
# src/master/server.py
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from master.protocol import decode_message, encode_message

logger = logging.getLogger(__name__)


@dataclass
class ClientConnection:
    client_id: str
    writer: asyncio.StreamWriter
    projects: set[str] | None = None  # None = all projects
    owned_task_ids: set[str] = field(default_factory=set)


class ClientServer:
    def __init__(
        self,
        on_message: Callable[[str, dict], Awaitable[None]],
        on_connect: Callable[[str], Awaitable[None]] | None = None,
        on_disconnect: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._on_message = on_message
        self._on_connect = on_connect
        self._on_disconnect = on_disconnect
        self._clients: dict[str, ClientConnection] = {}
        self._server: asyncio.Server | None = None
        self._socket_path: Path | None = None
        self._client_tasks: dict[str, asyncio.Task] = {}

    @property
    def clients(self) -> dict[str, ClientConnection]:
        return dict(self._clients)

    async def start(self, socket_path: Path) -> None:
        self._socket_path = socket_path
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        if socket_path.exists():
            socket_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_connection, path=str(socket_path),
        )

    async def stop(self) -> None:
        for cid, task in list(self._client_tasks.items()):
            task.cancel()
        for conn in list(self._clients.values()):
            try:
                conn.writer.close()
                await conn.writer.wait_closed()
            except Exception:
                pass
        self._clients.clear()
        self._client_tasks.clear()
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._socket_path and self._socket_path.exists():
            self._socket_path.unlink()

    async def send_to(self, client_id: str, msg: dict) -> None:
        conn = self._clients.get(client_id)
        if not conn:
            return
        try:
            conn.writer.write(encode_message(msg))
            await conn.writer.drain()
        except (ConnectionError, OSError):
            await self._remove_client(client_id)

    async def broadcast(
        self,
        msg: dict,
        *,
        filter_fn: Callable[[ClientConnection], bool] | None = None,
    ) -> None:
        data = encode_message(msg)
        for conn in list(self._clients.values()):
            if filter_fn and not filter_fn(conn):
                continue
            try:
                conn.writer.write(data)
                await conn.writer.drain()
            except (ConnectionError, OSError):
                await self._remove_client(conn.client_id)

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        # Peek at first message to distinguish legacy vs persistent
        first_line = await asyncio.wait_for(reader.readline(), timeout=5)
        if not first_line:
            writer.close()
            return

        first_msg = decode_message(first_line)
        if first_msg and "command" in first_msg:
            # Legacy request/response (master send, master stop, etc.)
            resp = self._handle_legacy(first_msg.get("command", ""), first_msg)
            writer.write(encode_message(resp))
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            return

        # Persistent TUI client connection
        client_id = uuid4().hex[:12]
        conn = ClientConnection(client_id=client_id, writer=writer)
        self._clients[client_id] = conn

        # Send hello
        writer.write(encode_message({
            "type": "hello", "client_id": client_id,
        }))
        await writer.drain()

        if self._on_connect:
            await self._on_connect(client_id)

        # Process the first message if it was a real client message
        if first_msg and "type" in first_msg:
            await self._on_message(client_id, first_msg)

        # Read loop
        task = asyncio.current_task()
        if task:
            self._client_tasks[client_id] = task
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                msg = decode_message(line)
                if msg:
                    await self._on_message(client_id, msg)
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            await self._remove_client(client_id)

    async def _remove_client(self, client_id: str) -> None:
        conn = self._clients.pop(client_id, None)
        self._client_tasks.pop(client_id, None)
        if conn:
            try:
                conn.writer.close()
                await conn.writer.wait_closed()
            except Exception:
                pass
            if self._on_disconnect:
                await self._on_disconnect(client_id)

    def _handle_legacy(self, command: str, request: dict) -> dict:
        if command == "status":
            return {"status": "ok", "clients": len(self._clients)}
        if command == "send":
            return {"status": "queued", "text": request.get("text", "")}
        if command == "stop":
            return {"status": "stopping"}
        return {"error": f"unknown command: {command}"}
```

- [ ] **Step 4: Run tests**

```bash
pytest tests/test_server.py -v
```
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/server.py tests/test_server.py
git commit -m "feat: ClientServer with persistent bidirectional connections"
```

---

### Task 3: DB schema migration — `owner_client_id`

**Files:**
- Modify: `src/master/db/schema.py`
- Test: `tests/test_db.py` (add to existing)

**Interfaces:**
- Consumes: nothing new
- Produces: `tasks.owner_client_id` column (nullable TEXT), `SCHEMA_VERSION = 8`

- [ ] **Step 1: Write failing test**

```python
# Append to tests/test_db.py

@pytest.mark.asyncio
async def test_migration_to_v8_adds_owner_client_id(store: Store) -> None:
    async with store:
        await initialize(store)
        rows = await store.fetch_all("PRAGMA table_info(tasks)")
        columns = {row["name"] for row in rows}
        assert "owner_client_id" in columns
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/test_db.py::test_migration_to_v8_adds_owner_client_id -v
```
Expected: FAIL — column does not exist

- [ ] **Step 3: Add migration**

In `src/master/db/schema.py`:

Add to `_TABLES` string, inside the `CREATE TABLE tasks` block, after the `target_ref TEXT,` line:
```sql
    owner_client_id TEXT,
```

Update `SCHEMA_VERSION`:
```python
SCHEMA_VERSION = 8
```

Add migration entry:
```python
    8: [
        ("tasks", "owner_client_id", "ALTER TABLE tasks ADD COLUMN owner_client_id TEXT"),
    ],
```

- [ ] **Step 4: Run test**

```bash
pytest tests/test_db.py::test_migration_to_v8_adds_owner_client_id -v
```
Expected: PASS

- [ ] **Step 5: Run all DB tests to confirm no regressions**

```bash
pytest tests/test_db.py -v
```
Expected: all PASS

- [ ] **Step 6: Commit**

```bash
git add src/master/db/schema.py tests/test_db.py
git commit -m "feat: schema v8 — add owner_client_id to tasks"
```

---

### Task 4: MasterDaemon — backend extracted from MasterApp

**Files:**
- Create: `src/master/daemon.py`
- Test: `tests/test_daemon.py`

**Interfaces:**
- Consumes: `ClientServer` from `master.server`, `encode_message` from `master.protocol`, `card_to_dict` from `master.protocol`, all existing backend components (Store, EventBus, SessionPool, etc.)
- Produces: `MasterDaemon` class with methods:
  - `start()` — initialize all backend components + ClientServer
  - `stop()` — shut down everything
  - `run()` — start + wait for shutdown signal
  - `request_shutdown()` — signal the daemon to stop

The daemon replaces `MasterApp` for server-side operation. `MasterApp` remains as-is for backward compatibility with existing tests — it will be deprecated later. The daemon is `MasterApp` minus TUI creation, with the event subscriber pushing to `ClientServer` instead of `self._tui`.

- [ ] **Step 1: Write failing test for daemon startup/shutdown**

```python
# tests/test_daemon.py
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.config import MasterConfig, ModelConfig, ProjectConfig, VoiceConfig


@pytest.fixture
def config(tmp_path: Path) -> MasterConfig:
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    return MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
        voice=VoiceConfig(enabled=False),
        models=ModelConfig(),
        batch_window=0.01,
        max_total_workers=4,
    )


@pytest.mark.asyncio
async def test_daemon_starts_and_stops(config: MasterConfig):
    from master.daemon import MasterDaemon

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()

        socket_path = config.data_dir / "master.sock"
        assert socket_path.exists()

        await daemon.stop()


@pytest.mark.asyncio
async def test_daemon_accepts_tui_client(config: MasterConfig):
    from master.daemon import MasterDaemon
    from master.protocol import decode_message, encode_message

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()

        try:
            socket_path = config.data_dir / "master.sock"
            reader, writer = await asyncio.open_unix_connection(str(socket_path))

            # Should receive hello with client_id
            hello_line = await asyncio.wait_for(reader.readline(), timeout=2)
            hello = decode_message(hello_line)
            assert hello["type"] == "hello"
            assert "client_id" in hello

            writer.close()
            await writer.wait_closed()
        finally:
            await daemon.stop()


@pytest.mark.asyncio
async def test_daemon_routes_input_from_client(config: MasterConfig):
    from master.daemon import MasterDaemon
    from master.protocol import decode_message, encode_message

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls, \
         patch("master.daemon.MasterRouter") as mock_router_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()
        mock_orch_cls.return_value.submit_task = AsyncMock()
        mock_router_cls.return_value.route = AsyncMock(return_value=[])
        mock_router_cls.return_value.start_batching = AsyncMock()
        mock_router_cls.return_value.stop_batching = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()
        await daemon._start_background()

        try:
            socket_path = config.data_dir / "master.sock"
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
            await reader.readline()  # hello

            writer.write(encode_message({"type": "input", "text": "fix the bug"}))
            await writer.drain()
            await asyncio.sleep(0.2)

            mock_router_cls.return_value.route.assert_called_once_with("fix the bug")

            writer.close()
            await writer.wait_closed()
        finally:
            await daemon.stop()


@pytest.mark.asyncio
async def test_daemon_stop_command_triggers_shutdown(config: MasterConfig):
    from master.daemon import MasterDaemon
    from master.protocol import decode_message, encode_message

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()

        daemon = MasterDaemon(config)
        await daemon.start()

        try:
            socket_path = config.data_dir / "master.sock"
            reader, writer = await asyncio.open_unix_connection(str(socket_path))
            await reader.readline()  # hello

            writer.write(encode_message({"type": "stop"}))
            await writer.drain()
            await asyncio.sleep(0.2)

            assert daemon._shutdown_event.is_set()

            writer.close()
            await writer.wait_closed()
        finally:
            await daemon.stop()
```

- [ ] **Step 2: Run tests to verify they fail**

```bash
pytest tests/test_daemon.py -v
```
Expected: FAIL with `ImportError`

- [ ] **Step 3: Implement MasterDaemon**

```python
# src/master/daemon.py
from __future__ import annotations

import asyncio
import logging
import os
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
from master.protocol import card_to_dict, encode_message
from master.recovery.startup import StartupRecovery
from master.roles.agent import Agent
from master.roles.agent import ProjectConfig as AgentProjectConfig
from master.roles.master import MasterRouter
from master.roles.worker import WorkerPool
from master.server import ClientServer
from master.sessions.factory import create_routing_backend
from master.sessions.pool import SessionPool
from master.tasks.orchestrator import Orchestrator
from master.ui.renderer import StreamRenderer
from master.worktree.manager import WorktreeManager

logger = logging.getLogger(__name__)


class MasterDaemon:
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

        # Client server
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
            # Notify all clients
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

        # Clean up PID file
        pid_path = self._config.data_dir / "master.pid"
        if pid_path.exists():
            pid_path.unlink(missing_ok=True)

    async def run(self) -> None:
        await self.start()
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
            ansi = rendered.plain if isinstance(rendered, str) else _text_to_ansi(rendered)
            task_id = record.data.get("task_id") if record.data else None

            def _filter(conn):
                if task_id and task_id in conn.owned_task_ids:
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

        # Inbox card updates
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

    def _card_belongs_to_client(self, card, conn) -> bool:
        # Card belongs to client if the card's task is owned by this client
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
        # Count orphaned tasks
        if self._store:
            count = await self._store.fetch_val(
                "SELECT COUNT(*) FROM tasks WHERE owner_client_id IS NULL "
                "AND status NOT IN ('done', 'failed', 'cancelled')"
            )
            await self._client_server.send_to(client_id, {
                "type": "ready", "orphaned_tasks": count or 0,
            })

    async def _on_client_disconnect(self, client_id: str) -> None:
        # Orphan this client's tasks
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
        self._queue_project_per_client[client_id] = projects[0] if projects and len(projects) == 1 else None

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

    async def _handle_input(self, client_id: str, text: str) -> None:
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
                "INSERT INTO tasks (id, project, status, summary, target_ref, scope, kind, owner_client_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (task.id, task.project, task.status.value,
                 task.summary, task.target_ref, scope_str, kind, client_id),
            )
            # Track ownership in connection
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

    async def _deliver_feedback(self, route) -> None:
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

    async def _handle_command(self, client_id: str, command: str) -> None:
        cmd = command.split()[0].lower()
        if cmd in ("/quit", "/exit"):
            # Client-only disconnect — handled by the TUI client itself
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

    async def _send_status(self, client_id: str) -> None:
        if not self._store or not self._client_server:
            return
        active_tasks = await self._store.fetch_val(
            "SELECT COUNT(*) FROM tasks WHERE status NOT IN ('done', 'failed', 'cancelled')"
        )
        active_workers = await self._store.fetch_val(
            "SELECT COUNT(*) FROM workers WHERE status IN ('starting', 'running')"
        )
        num_clients = len(self._client_server.clients)
        msg = f"tasks: {active_tasks or 0} active, workers: {active_workers or 0} active, clients: {num_clients}"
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

    def _render_task_dict(self, row) -> dict:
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
                            import json
                            data = json.loads(text)
                            input_text = data.get("text", "") if isinstance(data, dict) else str(data)
                            if input_text:
                                # Route to first connected client or handle headless
                                clients = self._client_server.clients if self._client_server else {}
                                first_client = next(iter(clients), None)
                                await self._handle_input(first_client or "__headless__", input_text)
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
        # Only clear this client's tasks
        conn = self._client_server.clients.get(client_id) if self._client_server else None
        if conn:
            task_ids = list(conn.owned_task_ids)
            if task_ids:
                placeholders = ", ".join("?" for _ in task_ids)
                await self._store.execute(
                    f"UPDATE tasks SET status = 'cancelled', "
                    "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') "
                    f"WHERE id IN ({placeholders}) AND status NOT IN ('done', 'failed', 'cancelled')",
                    tuple(task_ids),
                )
                if self._supervisor:
                    for tid in task_ids:
                        with suppress(Exception):
                            await self._supervisor.cancel_task(tid)
                conn.owned_task_ids.clear()

    # Merge, add, cancel, revert, set — adapted from MasterApp with client_id
    # for sending responses via socket instead of self._tui
    async def _send_event(self, client_id: str, text: str) -> None:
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
            await self._send_event(client_id, "usage: /add <path>[:<branch>] or /add <project>:<branch>")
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
        if self._bus:
            await self._bus.emit(EventType.TASK_CANCELLED, task_id=task["id"])

    async def _handle_revert(self, client_id: str, command: str) -> None:
        parts = command.split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else None
        task = await self._find_task(query, done_only=True)
        if not task:
            await self._send_event(client_id, "✗ no matching tasks")
            return
        # Revert logic — delegate to worktrees if available
        await self._send_event(client_id, f"✗ /revert not yet implemented in daemon mode")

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

    def _find_project(self, name: str):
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

    def _make_planner(self, project_name: str):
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
    """Convert Rich Text to ANSI-encoded string."""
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
```

- [ ] **Step 4: Run tests**

```bash
pytest tests/test_daemon.py -v
```
Expected: all PASS

- [ ] **Step 5: Run full test suite to check for regressions**

```bash
pytest --timeout=30 -x -q
```
Expected: all existing tests still pass

- [ ] **Step 6: Commit**

```bash
git add src/master/daemon.py tests/test_daemon.py
git commit -m "feat: MasterDaemon — backend extracted from MasterApp"
```

---

### Task 5: TUIClient — socket-backed TUI wrapper

**Files:**
- Create: `src/master/ui/client.py`
- Test: `tests/test_tui_client.py`

**Interfaces:**
- Consumes: `MasterTUI` from `master.ui.app`, `encode_message`/`decode_message`/`card_from_dict`/`answer_to_dict` from `master.protocol`
- Produces: `TUIClient` class with methods:
  - `connect(socket_path: Path)` — connect to daemon
  - `run()` — start TUI and socket read loop
  - `disconnect()` — close connection

- [ ] **Step 1: Write failing tests**

```python
# tests/test_tui_client.py
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.protocol import encode_message, decode_message


@pytest.mark.asyncio
async def test_tui_client_connects_and_receives_hello(tmp_path: Path):
    """TUIClient connects to a socket server and gets a hello."""
    from master.ui.client import TUIClient

    socket_path = tmp_path / "test.sock"

    # Start a fake server
    hello_sent = asyncio.Event()

    async def handle(reader, writer):
        writer.write(encode_message({"type": "hello", "client_id": "test-123"}))
        await writer.drain()
        hello_sent.set()
        # Keep connection alive briefly
        await asyncio.sleep(1)
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(socket_path))

    try:
        client = TUIClient(socket_path)
        await client.connect()
        assert client.client_id == "test-123"
        await client.disconnect()
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_tui_client_sends_input(tmp_path: Path):
    """TUIClient sends input messages to the server."""
    from master.ui.client import TUIClient

    socket_path = tmp_path / "test.sock"
    received: list[dict] = []

    async def handle(reader, writer):
        writer.write(encode_message({"type": "hello", "client_id": "c1"}))
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=2)
        msg = decode_message(line)
        received.append(msg)
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(socket_path))
    try:
        client = TUIClient(socket_path)
        await client.connect()
        await client.send_input("fix the bug")
        await asyncio.sleep(0.1)
        assert len(received) == 1
        assert received[0]["type"] == "input"
        assert received[0]["text"] == "fix the bug"
        await client.disconnect()
    finally:
        server.close()
        await server.wait_closed()
```

- [ ] **Step 2: Run tests to verify they fail**

```bash
pytest tests/test_tui_client.py -v
```
Expected: FAIL with `ImportError`

- [ ] **Step 3: Implement TUIClient**

```python
# src/master/ui/client.py
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from rich.text import Text

from master.protocol import (
    answer_to_dict,
    card_from_dict,
    decode_message,
    encode_message,
)

logger = logging.getLogger(__name__)


class TUIClient:
    def __init__(self, socket_path: Path) -> None:
        self._socket_path = socket_path
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task | None = None
        self._tui = None  # set in run()
        self.client_id: str | None = None
        self._orphaned_tasks: int = 0

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.open_unix_connection(
            str(self._socket_path),
        )
        # Read hello
        line = await asyncio.wait_for(self._reader.readline(), timeout=5)
        hello = decode_message(line)
        if hello and hello.get("type") == "hello":
            self.client_id = hello.get("client_id")

    async def disconnect(self) -> None:
        if self._read_task:
            self._read_task.cancel()
            try:
                await self._read_task
            except asyncio.CancelledError:
                pass
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass

    async def run(self, projects: tuple[str, ...] = (), version: str = "") -> None:
        from master.ui.app import MasterTUI

        self._tui = MasterTUI(
            on_input=self._on_input,
            on_answer=self._on_answer,
            projects=projects,
            on_queue_project=self._on_queue_project,
            version=version,
        )

        # Start socket read loop
        self._read_task = asyncio.create_task(self._read_loop())

        try:
            await self._tui.run_async()
        finally:
            await self.disconnect()

    async def send_input(self, text: str) -> None:
        await self._send({"type": "input", "text": text})

    async def _send(self, msg: dict) -> None:
        if self._writer:
            try:
                self._writer.write(encode_message(msg))
                await self._writer.drain()
            except (ConnectionError, OSError):
                logger.error("lost connection to daemon")

    async def _on_input(self, text: str) -> None:
        stripped = text.strip()
        # Handle client-local commands
        if stripped.lower() in ("/quit", "/exit"):
            if self._tui:
                self._tui.exit()
            return
        await self._send({"type": "input", "text": text})

    async def _on_answer(self, card_id: str, answers: list) -> None:
        await self._send({
            "type": "answer",
            "card_id": card_id,
            "answers": [answer_to_dict(a) if hasattr(a, "question_index") else a for a in answers],
        })

    async def _on_queue_project(self, project: str | None) -> None:
        projects = [project] if project else None
        await self._send({"type": "subscribe", "projects": projects})

    async def _read_loop(self) -> None:
        try:
            while self._reader:
                line = await self._reader.readline()
                if not line:
                    # Server disconnected
                    logger.info("daemon disconnected")
                    if self._tui and self._tui.is_running:
                        self._tui.add_event(None, Text("⚠ backend disconnected", style="bold red"))
                    break
                msg = decode_message(line)
                if msg:
                    await self._handle_server_message(msg)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("read loop error")

    async def _handle_server_message(self, msg: dict) -> None:
        msg_type = msg.get("type", "")

        if msg_type == "event":
            text = msg.get("text", "")
            if self._tui and self._tui.is_running:
                self._tui.add_event(None, text)

        elif msg_type == "inbox":
            cards = [card_from_dict(c) for c in msg.get("cards", [])]
            if self._tui and self._tui.is_running:
                self._tui.set_inbox_cards(cards)

        elif msg_type == "queue":
            lines = msg.get("lines", [])
            if self._tui and self._tui.is_running:
                rendered = self._render_queue(lines)
                self._tui.update_task_queue(rendered)

        elif msg_type == "clear_stream":
            if self._tui and self._tui.is_running:
                self._tui.clear_stream()

        elif msg_type == "ready":
            self._orphaned_tasks = msg.get("orphaned_tasks", 0)
            if self._orphaned_tasks and self._tui and self._tui.is_running:
                self._tui.add_event(
                    None,
                    Text(
                        f"⚑ {self._orphaned_tasks} orphaned task(s) available — /adopt all",
                        style="yellow",
                    ),
                )

        elif msg_type == "disconnect":
            reason = msg.get("reason", "unknown")
            if self._tui and self._tui.is_running:
                self._tui.add_event(None, Text(f"⚠ {reason}", style="bold red"))
                self._tui.exit()

        elif msg_type == "pong":
            pass

    def _render_queue(self, lines: list[dict]) -> Text:
        if not lines:
            return Text("  (no tasks)", style="dim")

        _KIND_ICONS = {
            "feature": "☐", "research": "🔍", "bug": "🐛", "chore": "🔧",
        }
        _STATUS_STYLES = {
            "queued": "dim", "planning": "cyan", "running": "green",
            "reviewing": "yellow", "waiting": "yellow", "integrating": "cyan",
        }

        result = Text()
        for task in lines:
            icon = _KIND_ICONS.get(task.get("kind", ""), "☐")
            status = task.get("status", "queued")
            style = _STATUS_STYLES.get(status, "")
            summary = task.get("summary", "")[:60]
            workers = task.get("active_workers", 0)
            orphaned = task.get("orphaned", False)

            line = f"  {icon} {summary}"
            if workers:
                line += f" [{workers}w]"
            if orphaned:
                line += " (orphaned)"
            result.append(line + "\n", style=style)
        return result
```

- [ ] **Step 4: Run tests**

```bash
pytest tests/test_tui_client.py -v
```
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/ui/client.py tests/test_tui_client.py
git commit -m "feat: TUIClient — socket-backed wrapper for MasterTUI"
```

---

### Task 6: CLI — detection, daemon fork, and wiring

**Files:**
- Modify: `src/master/__main__.py`
- Test: `tests/test_cli_daemon.py`

**Interfaces:**
- Consumes: `MasterDaemon`, `write_pid_file`, `read_pid_file`, `is_daemon_alive` from `master.daemon`; `TUIClient` from `master.ui.client`
- Produces: Updated `master run` (auto-detect → fork daemon or attach TUI), `master stop` command

- [ ] **Step 1: Write failing tests**

```python
# tests/test_cli_daemon.py
from __future__ import annotations

import asyncio
import json
import os
import signal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.daemon import is_daemon_alive, read_pid_file, write_pid_file


def test_write_and_read_pid_file(tmp_path: Path):
    write_pid_file(tmp_path)
    pid = read_pid_file(tmp_path)
    assert pid == os.getpid()


def test_read_pid_file_missing(tmp_path: Path):
    assert read_pid_file(tmp_path) is None


def test_is_daemon_alive_with_running_process(tmp_path: Path):
    write_pid_file(tmp_path)
    assert is_daemon_alive(tmp_path) is True


def test_is_daemon_alive_with_dead_pid(tmp_path: Path):
    pid_path = tmp_path / "master.pid"
    pid_path.write_text("999999999")  # almost certainly not running
    assert is_daemon_alive(tmp_path) is False


def test_can_connect_to_socket(tmp_path: Path):
    from master.__main__ import _can_connect_to_daemon
    # No socket → False
    assert _can_connect_to_daemon(tmp_path) is False
```

- [ ] **Step 2: Run tests to verify they fail**

```bash
pytest tests/test_cli_daemon.py -v
```
Expected: partial PASS (pid tests pass), `_can_connect_to_daemon` fails with `ImportError`

- [ ] **Step 3: Update `__main__.py`**

Add to `src/master/__main__.py`:

```python
# New imports at top
from master.daemon import MasterDaemon, is_daemon_alive, read_pid_file, write_pid_file


def _can_connect_to_daemon(data_dir: Path) -> bool:
    """Check if a daemon is alive and accepting connections."""
    import socket as _socket
    sock_path = data_dir / "master.sock"
    if not sock_path.exists():
        return False
    try:
        sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        sock.settimeout(2)
        sock.connect(str(sock_path))
        # Send legacy status check
        sock.sendall(json.dumps({"command": "status"}).encode() + b"\n")
        data = sock.recv(4096)
        sock.close()
        resp = json.loads(data)
        return resp.get("status") == "ok"
    except Exception:
        return False


def _fork_daemon(config: MasterConfig) -> None:
    """Double-fork the daemon into the background."""
    pid = os.fork()
    if pid > 0:
        # Parent — wait briefly for socket to appear
        sock_path = config.data_dir / "master.sock"
        for _ in range(50):  # 5 seconds
            time.sleep(0.1)
            if sock_path.exists():
                return
        raise RuntimeError("daemon did not start within 5 seconds")

    # First child — detach
    os.setsid()
    pid2 = os.fork()
    if pid2 > 0:
        os._exit(0)

    # Second child — this is the daemon
    # Redirect stdio to log file
    config.data_dir.mkdir(parents=True, exist_ok=True)
    log_path = config.data_dir / "master.log"
    log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(log_fd, 1)
    os.dup2(log_fd, 2)
    dev_null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(dev_null, 0)
    os.close(log_fd)
    os.close(dev_null)

    write_pid_file(config.data_dir)

    daemon = MasterDaemon(config)
    asyncio.run(daemon.run())
    os._exit(0)


def _run_tui_client(config: MasterConfig) -> None:
    """Connect a TUI client to the running daemon."""
    from master.ui.client import TUIClient

    socket_path = config.data_dir / "master.sock"
    client = TUIClient(socket_path)

    async def _run():
        await client.connect()
        try:
            import subprocess as _sp
            _head = _sp.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=config.root, capture_output=True, text=True,
            )
            version = _head.stdout.strip() if _head.returncode == 0 else "unknown"
        except Exception:
            version = "unknown"

        await client.run(
            projects=tuple(p.name for p in config.projects),
            version=version,
        )

    asyncio.run(_run())


def _stop_daemon(config: MasterConfig) -> int:
    """Send stop command to running daemon."""
    if not _can_connect_to_daemon(config.data_dir):
        print("No daemon running.")
        return 1
    sock_path = config.data_dir / "master.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(sock_path))
    sock.sendall(json.dumps({"command": "stop"}).encode() + b"\n")
    data = sock.recv(4096)
    sock.close()
    print("Daemon stopping.")
    return 0
```

Update the `main()` function's `run` branch:

```python
# Replace the existing run handler in main()
if cmd == "run":
    if _can_connect_to_daemon(config.data_dir):
        # Daemon already running — attach TUI client
        with preserve_terminal_input() if sys.stdin.isatty() else nullcontext():
            _run_tui_client(config)
    else:
        # No daemon — fork one, then attach TUI client
        _fork_daemon(config)
        with preserve_terminal_input() if sys.stdin.isatty() else nullcontext():
            _run_tui_client(config)
    return 0
```

Add `stop` subcommand to `build_parser()`:
```python
sub.add_parser("stop", help="stop the master daemon")
```

Add handler in `main()`:
```python
if cmd == "stop":
    return _stop_daemon(config)
```

- [ ] **Step 4: Run tests**

```bash
pytest tests/test_cli_daemon.py -v
```
Expected: all PASS

- [ ] **Step 5: Run full test suite**

```bash
pytest --timeout=30 -x -q
```
Expected: all PASS

- [ ] **Step 6: Commit**

```bash
git add src/master/__main__.py tests/test_cli_daemon.py
git commit -m "feat: master run auto-detects daemon, forks if needed, attaches TUI client"
```

---

### Task 7: Integration — wire everything together and end-to-end test

**Files:**
- Modify: `src/master/daemon.py` (minor fixes from integration)
- Create: `tests/test_client_server_e2e.py`

**Interfaces:**
- Consumes: All previous tasks
- Produces: End-to-end test proving: daemon starts, two TUI clients connect, input from client A creates a task owned by A, client B doesn't see it, client A disconnects, task becomes orphaned, client B adopts it.

- [ ] **Step 1: Write end-to-end integration test**

```python
# tests/test_client_server_e2e.py
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.config import MasterConfig, ModelConfig, ProjectConfig, VoiceConfig
from master.protocol import decode_message, encode_message


@pytest.fixture
def config(tmp_path: Path) -> MasterConfig:
    project_path = tmp_path / "myapp"
    project_path.mkdir()
    return MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig(name="myapp", path=project_path),),
        voice=VoiceConfig(enabled=False),
        models=ModelConfig(),
        batch_window=0.01,
        max_total_workers=4,
    )


@pytest.mark.asyncio
async def test_two_clients_independent_tasks(config: MasterConfig):
    from master.daemon import MasterDaemon

    with patch("master.daemon.SessionPool") as mock_pool_cls, \
         patch("master.daemon.create_routing_backend"), \
         patch("master.daemon.StartupRecovery") as mock_recovery_cls, \
         patch("master.daemon.Orchestrator") as mock_orch_cls, \
         patch("master.daemon.MasterRouter") as mock_router_cls:
        mock_pool_cls.return_value = MagicMock(
            warmup=AsyncMock(), shutdown=AsyncMock(), reap_idle=AsyncMock(),
        )
        mock_recovery_cls.return_value.scan = AsyncMock(return_value=[])
        mock_orch_cls.return_value.start = AsyncMock()
        mock_orch_cls.return_value.stop = AsyncMock()
        mock_orch_cls.return_value.submit_task = AsyncMock()
        mock_router_cls.return_value.start_batching = AsyncMock()
        mock_router_cls.return_value.stop_batching = AsyncMock()

        # Router returns a task route
        from master.core.entities import RouteResult
        from master.core.enums import RouteAction
        mock_router_cls.return_value.route = AsyncMock(
            return_value=[RouteResult(project="myapp", action=RouteAction.TASK, summary="test task")]
        )

        daemon = MasterDaemon(config)
        await daemon.start()
        await daemon._start_background()

        try:
            socket_path = config.data_dir / "master.sock"

            # Connect client A
            r_a, w_a = await asyncio.open_unix_connection(str(socket_path))
            hello_a = decode_message(await r_a.readline())
            client_a_id = hello_a["client_id"]
            # Read ready message
            ready_a = decode_message(await r_a.readline())
            assert ready_a["type"] == "ready"

            # Connect client B
            r_b, w_b = await asyncio.open_unix_connection(str(socket_path))
            hello_b = decode_message(await r_b.readline())
            client_b_id = hello_b["client_id"]
            ready_b = decode_message(await r_b.readline())

            # Client A sends a task
            w_a.write(encode_message({"type": "input", "text": "fix the router"}))
            await w_a.drain()
            await asyncio.sleep(0.3)

            # Verify task is owned by client A in DB
            from master.db.store import Store
            row = await daemon._store.fetch_one(
                "SELECT owner_client_id FROM tasks WHERE summary LIKE '%test task%'"
            )
            assert row is not None
            assert row["owner_client_id"] == client_a_id

            # Disconnect client A
            w_a.close()
            await w_a.wait_closed()
            await asyncio.sleep(0.2)

            # Task should now be orphaned
            row = await daemon._store.fetch_one(
                "SELECT owner_client_id FROM tasks WHERE summary LIKE '%test task%'"
            )
            assert row["owner_client_id"] is None

            # Client B adopts
            w_b.write(encode_message({"type": "adopt", "task_id": "all"}))
            await w_b.drain()
            await asyncio.sleep(0.2)

            row = await daemon._store.fetch_one(
                "SELECT owner_client_id FROM tasks WHERE summary LIKE '%test task%'"
            )
            assert row["owner_client_id"] == client_b_id

            w_b.close()
            await w_b.wait_closed()
        finally:
            await daemon.stop()
```

- [ ] **Step 2: Run the test**

```bash
pytest tests/test_client_server_e2e.py -v
```
Expected: PASS (may require minor fixes to daemon — iterate until passing)

- [ ] **Step 3: Run full test suite**

```bash
pytest --timeout=30 -x -q
```
Expected: all PASS including new tests

- [ ] **Step 4: Run linter**

```bash
ruff check .
```
Expected: clean

- [ ] **Step 5: Commit**

```bash
git add tests/test_client_server_e2e.py
git commit -m "test: end-to-end client/server TUI integration test"
```

---

## Verification

After all tasks, confirm:

```bash
pytest --timeout=30 -q          # all tests pass
ruff check .                     # lint clean
```

The system should support:
1. `master run` — starts daemon + attaches TUI (first time) or attaches TUI (daemon running)
2. `master run` (second terminal) — attaches second TUI to same daemon
3. `/quit` in TUI — disconnects that TUI, daemon keeps running
4. `/stop` in any TUI — shuts down the daemon
5. `master stop` — shuts down the daemon from any terminal
6. Tasks created in TUI-A are invisible to TUI-B
7. TUI-A disconnects → its tasks become orphaned → TUI-B can `/adopt all`
