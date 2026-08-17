# V2 Switchover

Replace the v1 boot path (`loop.py` → `MasterApplication`) with the v2 boot path
(`app.py` → `MasterApp`). Clean cut — no parallel period.

## Scope

Wire existing v2 components into a working boot path. Minimal viable feature set:
entry point, event→TUI subscriptions, background loops, command dispatch, graceful shutdown.

### Deferred

- Voice adapter wiring
- LiveServer real dispatch (CLI queries already work via `cli/commands.py` against SQLite)
- Headless render mode
- Source-change auto-restart
- Backlog polling (v2 is on-demand task creation only)
- Input retry loop

## Files Changed

| File | Change |
|---|---|
| `src/master/__main__.py` | Swap boot import, fix `master send` to write inbox file directly |
| `src/master/app.py` | Add subscriptions, background loops, command dispatch, shutdown |
| `src/master/hygiene/service.py` | Already exists — just instantiate in app |

~150-200 lines of new wiring code.

## 7. Dead Module Cleanup

Delete all v1-only modules (~10,700 lines). These are reachable only from `loop.py`
and have v2 replacements.

### `core/` — 4 files (4,593 lines)

| File | Contains | V2 replacement |
|---|---|---|
| `core/loop.py` | `MasterApplication` (v1 orchestrator) | `app.py` `MasterApp` |
| `core/queue.py` | `NotificationBus` | `events/bus.py` `EventBus` |
| `core/restart.py` | `SourceWatcher` | Deferred (auto-restart) |
| `core/router.py` | `InputRouter` | Was already dead — never wired |

### `harness/` — 5 files (4,402 lines)

| File | Contains | V2 replacement |
|---|---|---|
| `harness/acp.py` | `OpenCodeClient` (v1) | `sessions/client.py` |
| `harness/manager.py` | `ManagerPool`, `ProjectManager` | `roles/planner.py` + `roles/worker.py` |
| `harness/router.py` | `MasterLLMRouter` | `roles/master.py` `MasterRouter` |
| `harness/session.py` | `SessionRegistry` | `sessions/pool.py` `SessionPool` |
| `harness/worktree.py` | `WorktreeManager` (v1) | `worktree/manager.py` |

`harness/repository.py` is **kept** — used by `core/status.py` for the `monitor` CLI command.

### `learning/` — entire package (144 lines)

| File | Contains | V2 replacement |
|---|---|---|
| `learning/meta.py` | `MetaLearner` | `intelligence/learnings.py` |
| `learning/preferences.py` | `PreferenceStore` | `intelligence/experiences.py` |
| `learning/project.py` | `ProjectLearner` | `intelligence/learnings.py` |
| `learning/__init__.py` | Package init | Delete directory |

### `ui/` — 3 files (1,057 lines)

| File | Contains | V2 replacement |
|---|---|---|
| `ui/tui.py` | `MasterTUI` (v1 monolithic) | `ui/app.py` (v2 panel-based) |
| `ui/stream.py` | `StreamRenderer` (v1) | `ui/renderer.py` (v2) |
| `ui/layout.py` | `SplitLayout` | Was already dead — never wired |

`ui/voice_adapter.py` is **kept** — it's v2 code, deferred for voice wiring.

### `voice/` — entire package (452 lines)

| File | Contains | V2 replacement |
|---|---|---|
| `voice/capture.py` | `VoiceCapture` | `ui/voice_adapter.py` (deferred) |
| `voice/queue.py` | `InputQueue` | Direct input via `_handle_input` |
| `voice/turns.py` | Voice draft helpers | `ui/voice_adapter.py` (deferred) |
| `voice/__init__.py` | Package init | Delete directory |

### Total: 17 modules + 2 package inits = ~10,650 lines removed

### Kept but partially stale

`core/models.py` (1,444 lines) — still needed by CLI commands (`monitor`, `sessions`,
`backlog`). Contains types like `VoiceDraft`, `PendingRoute` that lose all consumers
after cleanup. Flag for a follow-up pass to trim dead types, but the file stays.

### CLI commands affected

| Command | Issue | Fix |
|---|---|---|
| `master send` | Imports `enqueue_input` from `loop.py` | Write directly to inbox dir |
| `master monitor` | Reads JSONL notifications (v2 uses SQLite) | Will need migration later |
| `master sessions` | Reads `RuntimeState` JSON (v2 uses SQLite) | Will need migration later |

## 1. Entry Point

`__main__.py` `run` command swaps:

```python
# Before
from master.core.loop import MasterApplication
app = MasterApplication(config)
asyncio.run(app.run(interactive=interactive))

# After
from master.app import MasterApp
app = MasterApp(config)
asyncio.run(app.run())
```

`loop.py` is deleted along with all other v1-only modules (see Section 7).

## 2. Event → TUI Wiring

Three subscriptions registered in `MasterApp.start()`, after component creation
and before TUI launch:

### 2a. EventBus → StreamRenderer → StreamPanel

```
EventBus.subscribe(callback)
  → callback receives EventRecord
  → StreamRenderer.render(record) → formatted text (or None if hidden)
  → MasterTUI.add_event(record, rendered_text)
```

The StreamRenderer already has per-EventType handlers and a hidden-events list.
The subscription bridges events to the TUI stream.

### 2b. InboxManager → InboxPanel

Subscribe to `EventType.INBOX_CREATED`, `INBOX_ANSWERED`, `INBOX_EXPIRED` events.
On any inbox event, call `InboxManager.pending()` to get current cards, then
`MasterTUI.set_inbox_cards(cards)`.

### 2c. Task status

Planner phase transitions already emit events (`TASK_CREATED`, `TASK_STATUS_CHANGED`,
`WORKER_STARTED`, etc.). These flow through subscription 2a — no extra wiring needed.

## 3. Background Loops

Three `asyncio.Task`s created in `start()`, cancelled in `stop()`:

| Loop | Interval | Action |
|---|---|---|
| Reaper | 60s | `SessionPool.reap_idle()` |
| Hygiene | 300s | `HygieneService.run_scan()` |
| Inbox watcher | 2s | Scan `data/state/inbox/`, feed through `_handle_input` |

Each loop is a simple `while True: await asyncio.sleep(interval); do_work()`
wrapped in try/except for CancelledError.

### Inbox watcher

Reads files from `data/state/inbox/` directory (same mechanism as v1's `_inbox_loop`).
Each file contains a text message. On discovery: read content, delete file, call
`_handle_input(content)`. This covers `master send` without needing LiveServer dispatch.

## 4. Command Dispatch

Added to `_handle_input()` before the routing step:

| Command | Action |
|---|---|
| `/quit` | Set stop event, exit TUI |
| `/status` | Query Store for active tasks + workers, emit status event |
| `/clear` | Clear the stream panel |

Unrecognized `/` commands emit an "unknown command" event to the stream.

## 5. Graceful Shutdown

`stop()` sequence:

1. Cancel background loop tasks (reaper, hygiene, inbox watcher)
2. `await SessionPool.shutdown()` — stops all OpenCode processes, shielded
3. `EventBus.close()` — flush pending writes
4. `Store.close()` — close SQLite connection

SessionPool shutdown uses `asyncio.shield()` to ensure processes stop even
on cancellation.

## 6. What loop.py Had That V2 Intentionally Drops

| V1 feature | Rationale |
|---|---|
| 6-role system (manager, planner, worker, reviewer, integrator, master) | Replaced by 3 roles (master, planner, worker). Simpler. |
| RuntimeState monolith | Replaced by SQLite entities. |
| NotificationBus pending input tracking | Replaced by InboxManager compound cards. |
| RepositoryCoordinator (gates, stashes, fencing) | Complexity not justified by usage. |
| PreferenceStore / ProjectLearner | Replaced by ExperienceRecorder + LearningExtractor. |
| Stream position persistence | Can add later if needed. |
| Manager queue snapshots in TUI | V2 TUI is simpler by design. |
