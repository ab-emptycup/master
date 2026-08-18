# Master

Master is a self-running Python orchestrator for OpenCode agents. It routes user input through a
persistent Master LLM, persists project work, runs project managers, planners, and isolated workers,
and keeps detailed progress available without filling the main stream.

## Architecture

- The Master router is a persistent OpenCode session. It returns structured decisions and direct
  answers using a bounded live status snapshot plus read, glob, and grep access.
- Each configured project has an on-demand persistent manager session.
- Planning uses task-scoped, tool-disabled planner sessions.
- Implementation uses task-scoped, tool-enabled worker sessions in Git worktrees.
- Python remains authoritative for task state, scheduling, pending inputs, repository actions,
  session lifecycle, and destructive controls.
- Runtime state is stored atomically; notifications are an append-only categorized JSONL stream.

OpenCode sessions run through the documented `opencode serve` HTTP API and remain attachable with
`opencode attach`. Master requires OpenCode `>=1.18.16` for JSON-schema structured output and native
context compaction. The Master session enables automatic compaction and pruning instead of resetting
after a fixed number of routes; each structured response is capability-checked when used.

## Install

Python 3.11+, Git, and OpenCode `>=1.18.16` are required.

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
master doctor
```

`master doctor` validates commands, the OpenCode baseline and advertised structured-output/compaction
API, configured base refs, and detached base checkouts. A detached checkout must set `base_branch`;
Master will not guess a branch from detached `HEAD` or dispatch workers against it.

## Configuration

Relative paths in `master.toml` are resolved from the configuration file.

```toml
[master]
data_dir = "data"
max_total_workers = 12
show_task_updates = false
auto_restart = true
use_worktrees = true

[voice]
enabled = false
command = ["whisper-stream", "-m", "models/ggml-base.en.bin"]
silence_seconds = 3
incomplete_silence_seconds = 12
clarification_timeout = 60
vad_threshold = 0.6

[[projects]]
name = "master"
path = "."
aliases = ["master-repo"]
max_workers = 4
# Optional. "main" and "refs/heads/main" both normalize to refs/heads/main.
base_branch = "main"
```

If `base_branch` is omitted, Master resolves and pins the base checkout's symbolic branch at startup.
Configured values must be valid local branch names and must resolve to a commit. Task lifecycle and
worker progress events are hidden from the main stream by default; `show_task_updates = true` changes
that initial preference. Restart a running Master process after changing `[[projects]]`; project
managers are created from configuration at startup. `max_total_workers` accepts values from 1 through
12.

## Run

```bash
master run
```

Type a task such as `implement session recovery on master`. It is persisted before planning. The TUI
shows the concise stream and pending inputs on the left, and live manager/task/worker state on the
right. `master run --no-input` runs without the TUI while retaining inbox and configured voice input.

Useful commands:

```text
/status
/status <project>
/status task <task-id>
/status manager <project>
/status worker <worker-id>
/answer <pending-id> <response>
/stream tasks on
/stream tasks off
/sessions
/voice on|off|toggle
/clear
/clearq
/quit
```

`/answer` is the deterministic fallback when more than one pending input could match. Plain declared
choices such as `commit`, `stash`, `hold`, or `cancel` resolve the single compatible prompt directly;
natural-language answers are routed with current task/project context. `master send` uses the same
input path.

`/stream tasks on|off` persists a runtime preference without rewriting `master.toml`.
`/clear` resets the Master conversation session and clears the stream.
`/clearq` cancels all active work and empties all manager task queues.

The queue defaults to `All`. Press `Ctrl+P` to cycle through configured projects and back to `All`;
the active project appears in the `QUEUE` heading. This filter affects only the visible queue for the
current run. Refreshes preserve it, and `/clearq` continues to cancel active work in every project.

The composer starts at one row, wraps and grows to ten terminal rows, then scrolls internally.
`Enter` submits and `Shift+Enter` inserts a newline. Internal newlines are preserved. `Escape` cancels
a voice draft, and typing `vv` with no active draft toggles recording. `Ctrl+Q` or `Ctrl+C` exits
gracefully; `Cmd+C` clears tasks only when no text is selected. Use `j`, `k`, or arrow keys in the
queue pane to navigate tasks.

## Dirty Repositories

Master never silently commits or stashes user work. When a new task targets a dirty checkout:

1. The task is persisted as queued.
2. A durable repository gate blocks planning and dispatch.
3. One prompt covers all affected tasks in that checkout.
4. The user chooses `commit`, `stash`, `hold`, or `cancel`.

`commit` asks the project manager to inspect and commit the pending changes under the repository
lock. `stash` captures tracked and untracked root/submodule changes, stores full object IDs behind
owned refs, and verifies cleanliness before releasing tasks. `hold` keeps tasks queued until external
cleanup makes the checkout clean. `cancel` cancels the gate's current task before planning; use
`/answer <pending-id> cancel <task-id>` to target another task on the gate.

After explicitly stashed work is no longer needed and repository work is idle, Master offers to
restore it or keep it stashed. Restoration applies the exact owned objects under repository locks and
drops them only after verification. Conflicts preserve the stash objects for explicit resolution.

Workers record their exact base ref and SHA. Before review and integration, stale worker branches are
rebased onto the latest configured base. Integration is ancestry-verified before cleanup; retained
branches and interrupted repository actions are reconciled on startup.

## Status And Monitoring

Natural-language orchestration questions can be answered by the Master LLM. `/status` is the
deterministic equivalent and uses the same structured status service as routing and monitoring.

From another terminal:

```bash
master send "fix the login bug on podium"
master sessions
master monitor
master monitor --project podium --task TASK_ID
master monitor --json --no-follow
master monitor --internal
opencode attach http://127.0.0.1:4001
```

`master monitor` is read-only. It prints a current snapshot, follows categorized events and material
runtime changes, and continues across Master restarts by reading durable files. `--project` and
`--task` filter both snapshots and follow output. `--json` emits versioned NDJSON, `--no-follow`
prints one snapshot, and `--internal` includes internal diagnostics and sensitive session detail.

## Restarts And Cancellation

Source changes under `src/master` restart automatically only while idle. During active LLM or
repository work, Master coalesces changed paths into one durable prompt: restart at the next safe
repository checkpoint, restart when idle, or cancel the restart. Replacement state is persisted and
live OpenCode servers are left available for reconnection.

Dirty-gate task cancellation is intentionally limited to queued tasks before planning or worker
dispatch. Active implementation is instead preempted through manager feedback and the existing task
state machinery; worker artifacts are never silently discarded.

## Data

- `data/backlogs/<project>.md`: human-editable project backlogs.
- `data/preferences/<project>/<role>.md`: learned manager, planner, and worker preferences.
- `data/meta/`: orchestrator-level learning interventions.
- `data/state/runtime.json`: versioned runtime state and action journals.
- `data/state/notifications.jsonl`: append-only categorized event history.
- `data/state/inbox/`: atomic messages created by `master send`.
- `data/state/worktrees/`: managed worker and recovery worktrees.

Backlogs support `queued`, `started`, `done`, `failed`, and `cancelled` states, dependencies, task
kinds, feedback, and priorities.

```bash
master backlog add master "Add a health endpoint" --kind feature
master backlog list master
master backlog state master TASK_ID started
```

## Development

```bash
ruff check .
pytest
```

Unit tests mock the OpenCode boundary; the real OpenCode end-to-end test is opt-in with
`RUN_OPENCODE_E2E=1`.

The isolated real-router smoke test is also manual:

```bash
RUN_OPENCODE_ROUTER_E2E=1 pytest tests/test_router_real_e2e.py -v
```

It starts its own Master and OpenCode processes against temporary repositories and data. It covers
direct answers, read-only routing, clarification context, project aliases, durable task creation,
process reuse, and graceful cleanup without touching configured project state. Set
`OPENCODE_ROUTER_E2E_MODEL` to override the router model or `ROUTER_E2E_TIMEOUT` to change the
default 45-second deadline.
