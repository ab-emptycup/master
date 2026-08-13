# Master

Master is a self-running Python orchestrator for OpenCode agents. It keeps one on-demand manager per
project, gives each backlog task to isolated workers, and presents only compressed decisions and inputs
to the user.

## What it does

- Routes keyboard, queued, and optional `whisper-stream` input to the right project manager.
- Runs persistent project managers and task-scoped workers as attachable OpenCode servers.
- Lets managers plan within their own session and supervise up to two workers by default.
- Isolates worker changes in git branches/worktrees and asks the manager to review and integrate them.
- Stores human-editable Markdown backlogs and role/project-scoped learned preferences.
- Batches an append-only notification stream while pinning unresolved inputs.
- Saves runtime state, reconnects live sessions after restart, and resumes interrupted backlog tasks.
- Watches its own Python source and restarts in place after self-development changes.

OpenCode documents ACP as a JSON-RPC stdio transport, which cannot be attached to by the TUI. Master
therefore uses the equivalent documented `opencode serve` HTTP API behind `harness/acp.py`; each
session remains directly attachable as required by the architecture.

## Install

Python 3.11+ and OpenCode are required.

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
master doctor
```

Edit `master.toml` to list managed repositories. Relative paths are resolved from the config file.

```toml
[master]
data_dir = "data"
max_total_workers = 6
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
```

## Run

```bash
master run
```

Type a task such as `implement session recovery on master`. The task is persisted immediately and
picked up without another user turn. Use `/sessions` in the running terminal or, from another shell:

```bash
master send "fix the login bug on podium"
master sessions
opencode attach http://127.0.0.1:4001
```

The interactive TUI keeps the master stream and prompt on the left. The right pane shows every
manager and its task queue, including inline planning, worker, review, and waiting states. Newly
received feedback can appear with a `feedback received` status; manager acknowledgements and
worker-forwarding messages stay out of the task queue. Voice uses its configured default on first
launch and remembers later changes across restarts. Type `vv` in the prompt to toggle recording;
changes are acknowledged in the stream. Speech builds one editable draft in the prompt. Complete
requests submit after three seconds of VAD-filtered silence; incomplete requests remain open for up
to twelve seconds. Press Enter or say `send it` or `that's it` to submit immediately, and press Escape
or say `cancel` to discard the draft. Follow-up answers remain scoped to a visible Master question for
60 seconds. Use `/clear` to reset the Master's conversation state, or `/clear-stream` to clear only
the visible and persisted Master stream. Neither command resets manager tasks. The `/voice on` and
`/voice off` commands are also available.
Use `/quit` or `Ctrl+Q` for a graceful shutdown. `master run --no-input` supports a background
process while retaining `master send` and configured voice input.

## Backlogs

Backlogs live at `data/backlogs/<project>.md`. They use `queued`, `started`, `done`, and `failed`
states, dependencies, task kinds, and priorities. User-created work defaults to priority 100;
manager/manual work defaults to 50.

```bash
master backlog add master "Add a health endpoint" --kind feature
master backlog list master
master backlog state master TASK_ID started
```

Managers can add tasks by editing the same Markdown store. Eligible tasks are automatically selected;
completed blockers unlock dependent tasks.

## Learning and state

- `data/preferences/<project>/<role>.md`: manager, planner, and worker preferences.
- `data/meta/`: notification, escalation, and orchestrator-level interventions.
- `data/state/runtime.json`: active sessions, tasks, routing context, and pending inputs.
- `data/state/notifications.jsonl`: append-only notification history.
- `data/state/inbox/`: atomic messages created by `master send`.

Corrections are routed to the relevant scoped preference file. Meta feedback such as
`the system is notifying me too often` updates the meta loop instead.

## Development

```bash
ruff check .
pytest
```

Network and process boundaries are abstracted so tests can run without launching a model-backed
OpenCode session.
