# Master Architecture

## Purpose

Master is a Python asyncio control plane for multiple OpenCode sessions. It turns user input and
Markdown backlog entries into isolated project work, preserves enough state to recover from process
replacement, and keeps routine execution quiet while exposing detail through status and monitoring.

## Components

```text
Typed, voice, or inbox input
        |
        v
MasterApplication (Python authority)
        |
        +-- MasterLLMRouter (persistent OpenCode session)
        |     structured decisions, direct answers, read/search tools
        |
        +-- ProjectManager: one persistent session per active project
        |     |
        |     +-- Planner: task-scoped, tool-disabled OpenCode session
        |     |
        |     +-- Worker(s): task-scoped, tool-enabled OpenCode sessions
        |           isolated branches and Git worktrees
        |
        +-- RepositoryCoordinator: identities, locks, gates, action journal
        +-- StatusService: shared snapshot and deterministic selectors
        +-- NotificationBus: append-only categorized event stream
        +-- Textual TUI / read-only external monitor
```

OpenCode's attachable `serve` HTTP API is wrapped by `OpenCodeClient`. Every manager and worker server
can be listed with `master sessions` and inspected with `opencode attach <url>` without transferring
control away from Master.

## Authority Boundaries

Python is authoritative for:

- Input journaling and idempotent route effects
- Backlog and task state transitions
- Scheduling, worker limits, and pending feedback
- Typed pending inputs and deterministic slash commands
- Repository gates, mutation actions, stash ownership, and locks
- Session processes, runtime persistence, restart coordination, and cleanup

The Master LLM interprets input, returns a validated structured decision, and can answer questions.
It cannot directly mutate orchestration state. Its tool policy allows read, glob, and grep across
configured project roots and the Master data directory while denying edit, shell, network, question,
subagent, and secret-file access.

Project managers hold project context, schedule competing tasks, supervise workers, review changes,
and perform integration or approved dirty-change commits. Planners produce bounded worker briefs in
separate ephemeral sessions. Workers implement one brief with full tools in an owned worktree.

## Input And Routing

Typed TUI input, voice turns, and `master send` inbox files enter the same durable input journal. The
Master router receives the input plus a bounded authoritative snapshot containing projects, tasks,
manager activity, workers, repository state, pending inputs, and recent significant events. OpenCode
returns JSON-schema structured output containing an answer, routes, or a clarification.

A decision can answer the user and route work in the same turn. Python validates the whole decision
and all live targets before applying any effect. Each effect has a stable ID and is persisted before
application so restart replay does not duplicate answers, tasks, feedback, or repository actions.
Transient routing failures retain input for retry and perform no keyword-based mutation.

Pending choices can be answered naturally. An exact option such as `stash` resolves the single
compatible prompt directly. `/answer <pending-id> <response>` selects a prompt deterministically when
several are open. Destructive controls inferred from natural language become explicit confirmation
prompts; slash commands remain the direct control path.

## Task Lifecycle

```text
queued backlog task
  -> repository admission guard
  -> manager scheduling decision
  -> task-scoped planner
  -> persisted plan with base ref and SHA
  -> worker artifact persisted
  -> worker session in owned worktree
  -> freshness/rebase and manager review
  -> ancestry-verified integration
  -> journaled cleanup
  -> done or failed
```

Admission runs after a task is persisted and again before planning and dispatch. Ready plans are
invalidated when task content, repository cleanliness, or the base SHA changes. Global and
per-project semaphores bound workers. Managers may queue, parallelize, or prioritize competing work.

Worker artifacts are distinct from OpenCode session records. They preserve project/task ownership,
worktree, branch, configured base ref, original/current base SHAs, worker head, and recovery status.
Before review, dirty worker work is committed or retained, stale branches rebase onto the latest base,
and unresolved semantic conflicts are escalated. Cleanup deletes only a verified merged branch and
clears the associated session metadata.

## Base Branches

Each project may configure `base_branch`. A short name such as `main` is normalized to
`refs/heads/main`; only valid local branch refs are accepted. If omitted, the base checkout's symbolic
branch is resolved once at startup and retained as the project's base ref.

`master doctor` blocks a detached base checkout without an explicit branch and reports configured
branches that do not resolve to commits. Runtime repository initialization enforces the same rule, so
planning and worker dispatch never guess from detached `HEAD`. Planning records, worker artifacts,
and session records persist the resolved base ref and SHA.

## Dirty Repository Gate

A task targeting a dirty checkout is first persisted as `queued`, then attached to a durable
repository gate. It remains queued but is ineligible while the gate is unresolved. Tasks and projects
sharing one checkout share one gate and one pending prompt; linked worktrees have separate checkout
gates while sharing the Git common-directory mutation lock.

The prompt offers four actions:

- `commit`: the project manager reviews all pending changes and creates coherent commits under the
  repository lock. Existing committed history is not rewritten.
- `stash`: Master stashes tracked and untracked changes across initialized submodules deepest-first,
  stores full object IDs behind owned refs, and releases tasks only after verifying all participants
  are clean.
- `hold`: the gate remains blocked and is released automatically after external cleanup.
- `cancel`: the current queued task becomes terminal `cancelled` before planning or dispatch. A
  targeted `/answer <pending-id> cancel <task-id>` removes another task from the same gate.

No repository mutation starts before the pending input is claimed and persisted. Every mutation has
a repository action record with participants, status, payload, result, and error. In-process locks and
process advisory locks are keyed by canonical Git common directories; multi-repository actions acquire
them in sorted order. Preconditions and results are verified because external Git commands do not
honor Master's locks.

Unregistered nested repositories block automatic commit and stash because their contents cannot be
captured safely.

## Stash Restoration

Stash ownership is explicit: each set records exact full OIDs, durable refs, repository paths,
pre-stash fingerprints, tasks, and status. A restore prompt appears only after all covered tasks are
terminal and no worker, waiting task, review, integration, cleanup, dirty base, or repository action
can conflict.

Restore applies the exact owned objects under all participant locks, root first and then descendants.
Entries and durable refs are dropped only after every application verifies. `keep stashed` records a
terminal choice and suppresses future prompts. Conflicts preserve all unresolved objects and require
explicit user or manager resolution.

## Recovery

Runtime state version 8 is written atomically to `data/state/runtime.json`. Categorized notification
records are appended separately to `data/state/notifications.jsonl`; pending-input revisions and
notification IDs make this non-atomic boundary reconcilable.

Startup performs recovery before normal scheduling:

- Reconnect live OpenCode sessions and discard stale duplicate manager sessions
- Replace Master sessions with stale prompt or tool-policy versions
- Fence any surviving manager session that may still own a repository action
- Reconcile nonterminal repository actions and stash sets from actual Git state
- Validate worker branch, worktree registration, common-directory ownership, and merge state
- Create managed recovery worktrees for genuine retained branches with missing worktrees
- Resume cleanup for integrated artifacts and mark genuinely missing work as lost
- Reset interrupted pending claims and planners safely
- Resume nonterminal input records without repeating applied route effects

The base checkout is never substituted for a missing worker worktree. Legacy runtime and notification
formats are migrated or inferred without rewriting append-only history.

## Status And Events

`StatusService` reads configuration, runtime state, backlogs, categorized history, and read-only Git
inspection. The Master context, `/status` selectors, TUI queue pane, and external monitor consume the
same schema. Snapshot rows and session tails are bounded and every omission is reported.

Deterministic selectors are:

```text
/status
/status <project-or-alias>
/status task <task-id>
/status manager <project-or-alias>
/status worker <worker-id>
```

Notifications carry stable categories instead of relying on display-text regular expressions. The
main stream shows user input, Master answers, required inputs, decisions, failures, and concise
completion summaries. Task lifecycle and worker progress are hidden unless the configured default or
persisted `/stream tasks on` override enables them. Repository mechanics, recovery, and lifecycle
events remain available in monitoring. Internal diagnostics never appear in the main stream.

`/clear-stream` stores a presentation timestamp and hides older TUI replay without deleting durable
events.

## External Monitor

`master monitor` constructs neither `MasterApplication` nor OpenCode clients. It uses read-only state
loading and follows the runtime and notification files across atomic replacement, truncation, and
process restarts.

- Default: print a snapshot, then follow categorized events and material progress changes.
- `--project` and `--task`: filter snapshot, event, and progress output.
- `--json`: emit versioned NDJSON.
- `--no-follow`: print exactly one snapshot and exit.
- `--internal`: include internal diagnostics and sensitive session detail.

Missing state is reported as stale and can be followed until it appears. Corrupt state fails without
initializing, moving, quarantining, or rewriting it. Malformed complete JSONL rows are diagnosed and
skipped; partial final records are retried.

## TUI And Voice

The Textual UI has a concise stream and pending-input panel beside manager/task/worker queues. The
composer is a soft-wrapping `TextArea`: it starts at one row, grows to ten rows, and then scrolls.
`Enter` submits, `Shift+Enter` inserts a newline, and internal newlines survive routing. Submission,
clear, and voice cancellation return it to minimum height.

Voice transcription builds one editable draft. `vv` toggles capture only when it is the final two
characters and no draft is active. `Escape` cancels the draft. Voice endpointing can submit complete
turns or retain incomplete ones for clarification.

## Cancellation And Restart

Repository-gate cancellation is safe only before planning or worker dispatch. It removes the queued
task from gate, schedule, planning, feedback, and runtime maps while preserving a cancelled backlog
record. It never deletes worker artifacts. Cancelling the current task advances the prompt; cancelling
the last task releases the gate without touching the dirty checkout.

`SourceWatcher` tracks added, removed, and modified Python files under `src/master`. If the system is
idle, it persists state and requests replacement. If an LLM request, worker, review, or repository
action is active, one coalesced pending input offers:

- Restart at the next safe repository checkpoint
- Restart when all active work is idle
- Cancel this restart request

Repository mutations are never interrupted. Replacement uses a persisted nonce, leaves independent
OpenCode servers available, and reconnects them on startup. Failed or interrupted replacement returns
to a visible recoverable prompt.

## OpenCode Contract

The supported baseline is OpenCode `>=1.18.16`. Master depends on:

- `opencode serve` session, message, status, abort, and delete endpoints
- JSON-schema prompt `format` and `info.structured` response metadata
- Prompt error metadata in `info.error`
- Inline permission policy through `OPENCODE_CONFIG_CONTENT`
- Native automatic compaction and pruning

`master doctor` starts a short-lived local server and inspects its OpenAPI document for the required
request, response, error, and compaction schema. It does not make a model request. Runtime structured
responses are validated again before any route is applied.

The Master process config enables automatic compaction and pruning, retains up to 12 recent turns and
16,000 recent tokens verbatim, and reserves a 12,000-token compaction buffer. Current runtime snapshots
remain authoritative after compaction. A structured response that lacks the required metadata fails
without applying routes; unrecoverable session failures replace the Master session.

## Data Layout

```text
data/
  backlogs/<project>.md
  preferences/<project>/<role>.md
  meta/
  state/runtime.json
  state/notifications.jsonl
  state/inbox/
  state/worktrees/
```

Backlogs are human-editable and support queued, started, done, failed, and cancelled tasks,
dependencies, priorities, kinds, and feedback. Runtime state contains the input journal, typed pending
inputs, repository gates/actions, stash sets, planning records, worker artifacts, manager activity,
session records, restart state, and presentation preferences.
