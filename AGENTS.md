# Master Orchestrator

Self-running Python orchestrator for OpenCode agents. Routes user input to project-scoped
managers, which plan tasks, spawn isolated workers in git worktrees, and integrate results.

## Quick reference

```bash
. .venv/bin/activate
pytest                    # 864 tests, all unit (no network/LLM)
ruff check .              # lint
master run                # start TUI
master doctor             # validate config + deps
master sessions           # list attachable OpenCode sessions
master send "do X"        # queue input from another terminal
```

## Architecture

```
User input → InputQueue → MasterLLMRouter (LLM, tool-disabled)
  → routes to ProjectManager (1 per project, LLM-backed)
    → Planner (tool-disabled, decomposes into worker briefs)
    → Workers (full tool access, isolated git worktrees)
    → Manager reviews + integrates worker branches
```

**Roles** (all run as OpenCode `serve` sessions):
- **Master router**: classifies input as task/feedback/answer/conversation/meta/status/control
- **Manager**: persistent per-project session, supervises workers, reviews, integrates
- **Planner**: ephemeral, decomposes a task into worker briefs (JSON only, no tools)
- **Worker**: task-scoped, works in a git worktree, can escalate to manager

**Key files**:
- `src/master/core/loop.py` — `MasterApplication`, main event loop (~1,770 lines)
- `src/master/harness/manager.py` — `ProjectManager`, `ManagerPool` (~1,300 lines)
- `src/master/harness/session.py` — `SessionRegistry`, process lifecycle
- `src/master/harness/router.py` — `MasterLLMRouter`, input classification
- `src/master/harness/worktree.py` — `WorktreeManager`, git worktree isolation
- `src/master/harness/acp.py` — `OpenCodeClient`, HTTP API for OpenCode
- `src/master/ui/tui.py` — Textual TUI (~720 lines)
- `src/master/ui/stream.py` — notification filtering/formatting
- `src/master/core/queue.py` — `NotificationBus`, append-only history
- `src/master/core/restart.py` — `SourceWatcher`, auto-restart on source change
- `src/master/tracking/tasks.py` — `Task`, state machine, feedback
- `src/master/tracking/backlog.py` — Markdown backlog persistence
- `src/master/config.py` — TOML config loading
- `src/master/tasks/supervisor.py` — `TaskSupervisor`, centralized planner claiming
- `src/master/eagle/` — Eagle browser-extension ingress (HTTP adapter, service, storage)

## Config

`master.toml` at project root. Key options:
- `max_total_workers` (12), `use_worktrees` (true), `auto_restart` (true)
- `backlog_poll_interval` (2.0s), `idle_timeout` (900s), `batch_window` (0.25s)
- `routing_timeout` (15.0s), `routing_confidence` (0.5)
- Per-project: `name`, `path`, `aliases`, `max_workers` (4)
- Voice: `enabled`, `silence_seconds` (3), `vad_threshold` (0.6)

## Data layout

- `data/backlogs/<project>.md` — human-editable Markdown backlogs (gitignored)
- `data/preferences/<project>/<role>.md` — learned corrections per role (gitignored)
- `data/meta/` — meta-learning interventions (gitignored)
- `data/state/runtime.json` — serialized runtime state (gitignored)
- `data/state/notifications.jsonl` — append-only stream history (gitignored)
- `data/state/inbox/` — atomic messages from `master send`
- `data/plans/` — design specs and plans (checked in)

## Testing

All 864 tests are fast unit tests using mocked OpenCode sessions. No network or LLM calls.
One real e2e test exists (`test_real_opencode_e2e.py`) gated behind `RUN_OPENCODE_E2E=1`.

Tests mock the OpenCode boundary (`SessionRegistry`, `OpenCodeClient`) and verify:
- Input routing, task lifecycle, scheduling decisions
- Backlog persistence, state round-trips, notification formatting
- TUI widgets, voice turns, terminal state restoration
- Manager/worker/planner interactions via canned responses

## Conventions

- Frozen dataclasses with `__slots__` for all models
- `StrEnum` for serialization-friendly state enums
- Atomic file writes (write-to-temp, rename) for state and backlogs
- Append-only JSONL for crash-safe history
- `asyncio.shield()` for operations that must complete on cancellation
- Semaphore-based concurrency (global + per-project)
- System prompts composed from base prompt + learned preferences

## Worktrees

Create worktrees with the master CLI, not `git worktree add`:

```bash
master worktree create <name>              # creates at projects/master/<name>
master worktree create <name> --from <branch>
```

After creation, symlink CLAUDE.md so the worktree reads the main copy:

```bash
cd projects/master/<name>
rm CLAUDE.md && ln -s ../../AGENTS.md CLAUDE.md
```

## TUI bindings

- `Ctrl+Q` / `Ctrl+C` — quit
- `Cmd+C` — clear tasks (when no text selected)
- `Escape` — cancel voice draft
- `j/k/↑/↓` — navigate task queue
- `vv` in input — toggle voice recording
- `/quit`, `/sessions`, `/voice`, `/clear`, `/clear-stream`, `/clear-tasks`
