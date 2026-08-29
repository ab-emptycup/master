# Client/Server TUI

Split the master orchestrator into a background daemon (backend) and lightweight TUI clients,
so multiple terminals can connect simultaneously to the same running instance.

## Motivation

Today `master run` starts the backend and TUI in-process. A second `master run` silently
corrupts shared state — both processes fight over the DB, socket, sessions, and inbox files.
The user wants multiple TUI windows for mental separation without managing named instances.

## Process model

```
master run (terminal 1)
  → check data/master.sock health
  → no backend → fork daemon → connect TUI client

master run (terminal 2)
  → check data/master.sock health
  → backend alive → connect TUI client

master stop (any terminal)
  → send stop command via socket
  → daemon shuts down gracefully
  → all connected TUIs receive disconnect
```

### Daemon lifecycle

The daemon is the current `MasterApp` minus the TUI. It:

- Double-forks to detach from the launching terminal
- Writes PID to `data/master.pid` (atomic write-rename)
- Redirects stdout/stderr to `data/master.log`
- Listens on `data/master.sock` for client connections
- Owns: DB, session pool, worker pool, orchestrator, router, event bus, all background loops
- Shuts down on: `/stop` from any TUI, `master stop` CLI, SIGTERM

On startup, the daemon checks `data/master.pid`. If a PID file exists and the process is alive,
abort with an error. If the PID file exists but the process is dead, clean up and start.

### TUI client lifecycle

The TUI client is `MasterTUI` connected to the daemon via the socket protocol. It:

- Connects to `data/master.sock`
- Receives a `client_id` from the daemon
- Renders stream, task queue, and inbox from server-pushed messages
- Sends user input and inbox answers to the daemon
- Exits on `/quit`, `/exit`, `Ctrl+Q` — daemon unaffected
- Can send `/stop` to shut down the daemon

### Detection logic in `master run`

```
1. If data/master.sock exists:
   a. Try connect + health check (timeout 2s)
   b. If healthy → start TUI client, connect to socket
   c. If unhealthy → clean up stale socket/pid, start daemon + TUI client
2. If data/master.sock missing:
   a. Start daemon (fork), wait for socket to appear (timeout 5s)
   b. Connect TUI client
```

## Socket protocol

Persistent bidirectional, newline-delimited JSON over Unix domain socket.

### Framing

Each message is a single JSON object followed by `\n`. No length prefix — lines are
short enough that newline framing is sufficient.

### Connection handshake

```
client connects
server → { "type": "hello", "client_id": "uuid", "version": "..." }
client → { "type": "subscribe", "projects": ["master"] }  // or null for all
server → { "type": "ready", "orphaned_tasks": 3 }
```

### Client → Server messages

| Type | Fields | Purpose |
|---|---|---|
| `input` | `text` | User typed a task or command |
| `answer` | `card_id`, `answers` | User answered an inbox card |
| `subscribe` | `projects` | Set project filter (null = all) |
| `adopt` | `task_id` or `"all"` | Claim orphaned tasks |
| `ping` | | Keepalive |
| `stop` | | Shut down the daemon |

### Server → Client messages

| Type | Fields | Purpose |
|---|---|---|
| `hello` | `client_id`, `version` | Connection established |
| `ready` | `orphaned_tasks` | Handshake complete, count of orphaned tasks |
| `event` | `text`, `style` | Stream line (pre-rendered, ANSI-encoded) |
| `inbox` | `cards` | Full inbox card list (JSON-serialized CompoundCards) |
| `queue` | `lines` | Full task queue (list of task data objects) |
| `clear_stream` | | Clear the stream panel |
| `disconnect` | `reason` | Daemon shutting down |
| `pong` | | Keepalive response |
| `error` | `message` | Error response |

### Server-side filtering

The daemon maintains a `ClientConnection` per connected TUI:

```python
@dataclass
class ClientConnection:
    client_id: str
    writer: asyncio.StreamWriter
    projects: set[str] | None    # None = all projects
    owned_task_ids: set[str]     # tasks created by this client
```

Event routing rules:
- An event with a `task_id` → send only to the client that owns that task
- An event with a `project` but no `task_id` → send to clients subscribed to that project
- System events (lifecycle, errors) → send to all clients
- Inbox cards → send only to the owning client
- Task queue refreshes → each client gets only its owned tasks + orphaned tasks
- Orphan notices → broadcast to all clients

### Rendering location

Rendering stays server-side. The daemon runs `StreamRenderer` and `_render_task_line()` as today.
Output is serialized as ANSI-encoded strings in `event` and `queue` messages. The TUI client
displays them via `Text.from_ansi()`.

Inbox cards are the exception — they're sent as structured JSON because the TUI needs to
render interactive question/option widgets from the data.

## Task ownership

### Schema change

Add `owner_client_id TEXT` to the `tasks` table. Nullable — null means orphaned.

### Ownership rules

- Task created via `input` message → `owner_client_id` set to the sending client
- Client disconnects → its tasks' `owner_client_id` set to null (orphaned)
- `/adopt <task-id>` → sets `owner_client_id` to the adopting client
- `/adopt all` → sets all orphaned tasks' `owner_client_id` to the adopting client
- `/transfer <task-id>` → not in v1; future addition if needed

### Orphan lifecycle

1. Client disconnects (graceful `/quit` or connection drop)
2. Daemon sets all tasks with that `owner_client_id` to `owner_client_id = NULL`
3. Workers keep running — the daemon owns execution, not the TUI
4. When any client connects, the `ready` message includes the orphaned task count
5. Client can `/adopt` to take ownership

### Inbox card ownership

Inbox cards are tied to tasks, and tasks have owners. An inbox card for an orphaned task
is held by the daemon until the task is adopted, then delivered to the new owner.

## Existing coupling (what changes)

### Current interface (3 in, 5+2 out)

TUI → Backend:
1. `on_input(text)` → becomes `input` message
2. `on_answer(card_id, answers)` → becomes `answer` message
3. `on_queue_project(project)` → becomes `subscribe` message

Backend → TUI:
1. `add_event(record, rendered)` → becomes `event` message (ANSI-encoded)
2. `set_inbox_cards(cards)` → becomes `inbox` message (JSON)
3. `update_task_queue(text)` → becomes `queue` message (ANSI or structured)
4. `clear_stream()` → becomes `clear_stream` message
5. `exit()` → becomes `disconnect` message

Property reads:
1. `is_running` → tracked by connection state in `ClientConnection`

### MasterApp split

`MasterApp` splits into two classes:

**`MasterDaemon`** (new, in `src/master/daemon.py`):
- Everything `MasterApp` does today minus TUI creation
- Replaces `LiveServer` with `ClientServer` (persistent connections)
- Event subscriber pushes to connected clients instead of `self._tui`
- `_refresh_task_queue()` pushes per-client filtered results
- Inbox events push cards to the owning client
- Handles `/stop` from any client

**`TUIClient`** (new, in `src/master/ui/client.py`):
- Connects to daemon socket
- Wraps `MasterTUI` with socket-backed callbacks:
  - `on_input` → send `input` message
  - `on_answer` → send `answer` message  
  - `on_queue_project` → send `subscribe` message
- Receives messages in a read loop, dispatches to TUI methods:
  - `event` → `tui.add_event(None, Text.from_ansi(msg["text"]))`
  - `inbox` → `tui.set_inbox_cards(deserialize(msg["cards"]))`
  - `queue` → `tui.update_task_queue(Text.from_ansi(...))`
  - `clear_stream` → `tui.clear_stream()`
  - `disconnect` → `tui.exit()`

### CLI changes

`src/master/__main__.py`:

```
master run    → detect backend, fork daemon if needed, start TUI client
master stop   → send stop command to socket
master send   → unchanged (short-lived socket command)
master status → query daemon via socket (enhanced from current stub)
```

### Files affected

| File | Change |
|---|---|
| `src/master/app.py` | Split into daemon.py; remove TUI references |
| `src/master/cli/socket.py` | Replace with client_server.py (persistent connections) |
| `src/master/ui/app.py` | Keep as-is; MasterTUI interface unchanged |
| `src/master/ui/client.py` | New: TUIClient wrapping MasterTUI with socket I/O |
| `src/master/daemon.py` | New: MasterDaemon (MasterApp minus TUI, plus client mgmt) |
| `src/master/__main__.py` | Add detection logic, daemon fork, TUI client launch |
| `src/master/db/schema.py` | Add owner_client_id to tasks table |
| `src/master/ui/inputs_panel.py` | Serialize/deserialize CompoundCard to/from JSON |
| `src/master/core/entities.py` | Add to_dict/from_dict on CompoundCard, Question, Answer |

### What stays the same

- `MasterTUI` class and all widget code — interface unchanged
- `StreamRenderer` — stays in the daemon, same rendering logic
- Session pool, worker pool, orchestrator, router — unchanged
- Worktree management, git integration — unchanged
- EventBus — unchanged internally; daemon subscribes and forwards to clients
- DB schema — only addition is `owner_client_id` column

## Slash command changes

| Command | Today | After |
|---|---|---|
| `/quit`, `/exit` | Shuts down everything | Disconnects TUI client only |
| `/stop` | N/A | Shuts down the daemon |
| `/adopt <id>` | N/A | Adopt an orphaned task |
| `/adopt all` | N/A | Adopt all orphaned tasks |
| `/status` | Shows counts in stream | Also shows connected clients |
| `/clear`, `/clearq` | Unchanged | Scoped to this client's view |

## Edge cases

**Daemon crash**: TUI clients detect broken socket, show "backend disconnected" and exit.
Next `master run` cleans up stale PID/socket and starts fresh.

**TUI crash**: Daemon detects broken writer in the client connection, marks tasks orphaned.
No effect on other clients or running workers.

**Concurrent input**: Two TUIs both type tasks at the same time. Each task gets a different
`owner_client_id`. Router and orchestrator handle them independently. Session pool manages
concurrency via its existing semaphore.

**Same task from two TUIs**: Not possible — each input creates a new task owned by the
sending client. Two clients can't accidentally modify the same task unless one adopts it.

**Log access**: `data/master.log` is the daemon's stdout/stderr. Useful for debugging
daemon issues. Consider log rotation (or truncation on startup).

## Not in scope

- Task transfer between TUIs (future: `/transfer <task-id> <client-id>`)
- Persistent client identity across reconnects (clients are ephemeral)
- Remote TUI clients (TCP socket — currently Unix domain only)
- TUI-specific stream history (all clients start with a fresh stream on connect;
  future: replay last N events on connect)
