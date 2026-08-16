# Architecture Revamp

Rewrite the core orchestration layer (loop.py, manager.py) from scratch.
Keep peripheral code (worktree, session management). Redesign the TUI.
Reduce from 6 roles to 3. Replace monolithic RuntimeState with SQLite.

## Roles

Three roles. Down from six (master, manager, planner, worker, reviewer, integrator).

### Master

Single instance, always running. No persistent LLM session.

- Batches rapid-fire inputs (1s window) before routing
- Rule-based routing first (project aliases, keywords)
- LLM fallback for ambiguous inputs (temporary session from pool, released after)
- LLM fallback receives full task queue + recent stream as context
- Still ambiguous after LLM → adds "which project?" to inbox
- Maintains task queue and inbox

### Planner

One per active task. Lives for the task's lifetime.

Six phases (not every task hits all of them):

| Phase | Purpose |
|---|---|
| **Research** | Deep codebase exploration. Completes before any user questions. |
| **Design** | Batched compound questions with recommended answers. Follow-up clarifications pre-researched for recommended choices, shown only if user picks that recommendation. |
| **Plan** | Decompose into worker briefs. Identify file conflicts. Decide parallelism vs serialization. |
| **Execute** | Spawn workers. Handle escalation events. Re-engage workers or spawn new ones as needed. |
| **Review** | Plan adherence, correctness, security review. E2e tests if relevant. Runs after workers' own tests/lint pass. |
| **Integrate** | Rebase on main. Fast-forward only (no merge commits). Cleanup worktree. |

Rules:
- Simple bug fixes may skip Research and Design
- Trivial changes: planner self-executes (edit, test, verify, done) without spawning workers
- Planner owns subtask lifecycle — decides completion, can spin up new workers if review reveals gaps
- Planner continues research while waiting for inbox answers

### Worker

One per subtask. Leaf node. Cannot spawn subagents.

- Executes a single brief in the task's shared worktree
- Runs its own tests and lint before reporting complete
- Stays alive until the **task** completes (not subtask), so planner can re-engage for fixes without recreating context
- Structured escalation events (see [Worker Escalation](#worker-escalation))
- Pauses on blocking events, continues on informational ones

## Worktree Model

One worktree per task, not per worker.

- Multiple workers may operate in the same worktree if their files don't conflict
- Planner decides parallelism: non-conflicting workers run concurrently, conflicting workers serialize
- Prefer re-planning to avoid conflicts; fall back to serialization if unavoidable

### Naming

Both are strictly internal plumbing. Never shown to user.

| Entity | Pattern | Example |
|---|---|---|
| Branch | `m/{task_short_id}/{worker_index}` | `m/a3f2/1`, `m/a3f2/2` |
| Worktree | `{project}/.worktrees/{task_short_id}/` | `myapp/.worktrees/a3f2/` |

## State & Persistence

SQLite database. Single source of truth for both live queries and offline CLI.

### Tables

All plural nouns.

| Table | Purpose | Key columns |
|---|---|---|
| `events` | Append-only event log | id, timestamp, type, task_id, worker_id, project, data (JSON) |
| `tasks` | Current task state | id, project, status, kind, summary, planner_session, worktree_path |
| `workers` | Current worker state | id, task_id, status, brief_summary, session_id |
| `sessions` | OpenCode process pool | id, role, pid, port, status, task_id |
| `inbox` | Pending user inputs | id, task_id, questions (JSON), answers (JSON), status |
| `experiences` | Per-role, per-project observations | id, project, role, category, content, source_task_id, timestamp |
| `learnings` | Generalized guidelines | id, project (nullable), role (nullable), content, confirmed, source_experience_ids (JSON), timestamp |

### Status Enums

Single-word values.

| Entity | Statuses |
|---|---|
| Task | `queued` `planning` `running` `reviewing` `integrating` `done` `failed` `cancelled` |
| Worker | `starting` `running` `blocked` `done` `failed` |
| Session | `warming` `idle` `active` `failed` |
| Inbox item | `pending` `answered` `expired` |

### Event Types

Exhaustive taxonomy. Every state change emits one event.

| Category | Events |
|---|---|
| Routing | `input_received` `input_batched` `input_routed` `route_failed` |
| Task | `task_created` `task_queued` `task_started` `task_completed` `task_failed` `task_cancelled` |
| Planning | `research_started` `research_complete` `questions_queued` `questions_answered` `plan_created` `plan_revised` |
| Execution | `worker_started` `worker_progress` `worker_escalation` `worker_complete` `worker_failed` `planner_self_executed` |
| Review | `review_started` `review_passed` `review_failed` `rework_requested` |
| Integration | `rebase_started` `rebase_conflict` `rebase_resolved` `merge_complete` `cleanup_complete` |
| Session | `session_created` `session_released` `session_failed` `session_reaped` |
| Learning | `experience_recorded` `learning_extracted` `learning_confirmed` `learning_rejected` |

## Flows

### Input Routing

```
User input
  → Master batches (1s window)
  → Rule-based match (project aliases, keywords)
    → Match found → route to project planner
    → No match → LLM fallback (temp session, full task queue + stream context)
      → Classified → route to project planner
      → Still ambiguous → inbox: "which project?"
```

### Task Lifecycle

```
task:queued
  → Planner claims task
  → task:planning
    → Research codebase
    → Trivial?
      → Yes → Planner self-executes → task:reviewing
      → No → Questions needed?
        → Yes → Batch to inbox, continue research while waiting
        → Answers arrive
      → Plan subtasks, assess file conflicts
      → Spawn workers
  → task:running
    → Workers execute
      → Parallel if non-conflicting files
      → Serialized if conflicting files
    → Worker escalation? → Planner handles, may re-plan or spawn new workers
    → All workers done
  → task:reviewing
    → Planner reviews (plan adherence, correctness, security)
    → Issues found?
      → Yes → Re-engage existing workers or spawn fix workers → task:running
      → No → task:integrating
  → task:integrating
    → Rebase on main, fast-forward
    → Conflict?
      → Yes → Planner resolves or prompts user
      → No → merge complete
    → Cleanup worktree
  → task:done
```

### Worker Escalation

Worker emits typed event. Planner handles by type.

| Event | Planner response |
|---|---|
| `need_clarification` | Answer from plan context, or forward to inbox |
| `scope_larger_than_expected` | Re-plan. May split into new workers. |
| `dependency_blocked` | Serialize conflicting workers, or re-plan |
| `tests_failing` | Worker retries with failure context (up to 3×), then fails |

### Inbox Lifecycle

```
Planner batches questions
  → Inbox item created (status: pending)
  → TUI shows compound card in inbox panel
  → User selects options / types answers
  → Inbox item: answered
  → Planner receives answers
    → Recommended choice selected → show pre-researched follow-ups
    → Non-recommended choice → planner adapts
```

### Experience & Learnings

**Experience sources** — recorded automatically during task execution:

| Source | What's captured |
|---|---|
| User correction | What was wrong + what was right |
| Costly back-and-forth | Exchange patterns that wasted turns |
| User inputs | Decisions and preferences expressed |
| Review findings | What the planner caught in review |
| Worker outcomes | Success/failure + context |

**Learning extraction** — triggered three ways:

1. **On every new experience** — lightweight check: does this match 2+ existing experiences?
2. **Periodic sweep** — scans unprocessed experiences for patterns
3. **User trigger** — `master learnings review` or `/learnings` in TUI

**Extraction flow:**

```
New experience recorded
  → Query similar experiences (same role, project, or category)
  → 2+ matching pattern?
    → Yes → Draft candidate learning
    → Add to inbox: "I noticed X across N tasks. Generalize as: Y?"
      → User confirms → learning activated (scoped by project + role)
      → User rejects → candidate discarded, experiences annotated
    → No → experience stored, no action
```

**Scope** — two axes:

|  | Project-specific | Cross-project |
|---|---|---|
| **Role-specific** | "In auth-service, workers use the custom test harness" | "Workers run lint before reporting done" |
| **General** | "auth-service uses composition over inheritance" | "Batch all clarifying questions" |

**Prompt injection:** Active learnings appended to the relevant role's system prompt, filtered by project scope. A planner for project X gets: global learnings + project X learnings + planner-role learnings.

## Session Lifecycle

- Pre-warm pool of OpenCode sessions
- Cache sessions until their task is relevant
- Planner sessions live for the task lifetime
- Worker sessions created per subtask, stay alive until task completes (re-engageable)
- Master LLM session per consolidated request batch (temporary, released after routing)

## Crash Recovery

On startup, query `tasks` table for non-terminal statuses.

| Condition | Action |
|---|---|
| Planner session alive | Resume |
| Planner session dead, worktree exists | Restart planner, re-derive state from events |
| Worktree has uncommitted changes | Prompt user: continue or discard |

## Multi-project

Fully independent. Projects share only the global worker limit.
No cross-project dependencies. No shared context.

## Stream Format

The stream is the user's primary window into the system. Every line earns its place.

### Rules

- No line wrapping — each event is one line max
- Bulleted list for multi-item groupings
- Task identifiers left-padded to fixed column, colon aligned vertically

### Color Coding

| Color | Meaning |
|---|---|
| dim/gray | Lifecycle events (started, created) |
| white | Normal progress |
| cyan | Planner decisions and choices |
| yellow | Attention needed (inbox, escalation) |
| red | Failures (tests, conflicts) |
| green | Completions (done, merged) |

### Visible Events

```
▸ auth          : using JWT, session table, 15min expiry      # cyan
▸ auth          : 3 workers planned                           # white
▸ auth[2]       : circular import in models, refactored       # yellow
▸ auth[1]       : blocked on shared config, waiting           # yellow
▸ auth[3]       : 2 tests failing in test_session.py          # red
✓ auth          : merged — routes.py, models.py, config.py    # green
✓ auth          : merged — 7 files                            # green
▸ auth          : rebase conflict — "add sessions" vs "ref…"  # red
✓ auth          : done                                        # green
✗ auth          : failed — review found security issue        # red
? auth          : 2 questions waiting                         # yellow
```

### Hidden (never shown)

- Full plans
- File paths in worker progress
- Session lifecycle (warming, idle, reaped)
- Individual git operations
- Internal event IDs or metadata
- Branch names, worktree paths, git internals

## TUI

Three panels: stream, inbox, input.

### Non-voice Mode

```
┌─ Stream ──────────────────────────────────────────────┐
│                                                       │
│                                                       │
│ ▸ auth          : using JWT, session table, 15min exp │
│ ▸ auth          : 3 workers planned                   │
│ ▸ auth[2]       : circular import in models, refactrd │
│ ✓ api-v2        : merged — 3 files                    │
│ ? auth          : 2 questions waiting                 │
│                                                       │
│                                                       │
├─ Inbox (2) ───────────────────────────────────────────┤
│ ▶ auth (2 questions)                                  │
│   1. Session storage?  ► [JWT]  opaque  other         │
│   2. Token expiry?     ► [1h]   24h     custom        │
│ ▷ api-v2 (1 question)                                 │
├───────────────────────────────────────────────[Tab]───┤
│ >                                                     │
└───────────────────────────────────────────────────────┘
```

### Voice Mode

Questions serialized vertically with letter codes. One compound card at a time.

```
├─ Inbox (2) ─────────────────────────────────────────┤
│ ▶ auth (2 questions)                                │
│                                                     │
│   1. Session storage? (rec: a)                      │
│      a. JWT                                         │
│      b. opaque                                      │
│      c. other                                       │
│                                                     │
│   2. Token expiry? (rec: a)                         │
│      a. 1h                                          │
│      b. 24h                                         │
│      c. custom                                      │
│                                                     │
├─────────────────────────────────────────────[voice]──┤
│ 🎙 listening...                                      │
└─────────────────────────────────────────────────────┘
```

User speaks: `"one a, two b"` or `"go with recommendations"` or `"one a but make expiry 24 hours"`.

### Panel Behavior

- Stream takes all available height minus inbox and input
- Stream auto-scrolls pinned to bottom. 2 empty lines padding above inbox/input.
- Manual scroll up detaches; new event indicator pulls back down
- Inbox collapses to 0 lines (no panel, no border) when empty
- Inbox expands to show active card, max ~30% terminal height
- Input grows vertically with content, no fixed height
- Voice mode: one compound card at a time, next appears after current is answered

### Keybindings

| Key | Action |
|---|---|
| `Tab` | Toggle input mode: inbox answer ↔ new task |
| `↑/↓` | Navigate inbox cards / questions |
| `←/→` | Select option within a question |
| `Enter` | Submit answers (inbox) or send input (task) |
| Typing | Clarification on current question, or free-form answer |
| `Ctrl+Q` | Quit |
| `Ctrl+C` | Cancel current task (when no text selected) |
| `j/k` | Navigate task list (overlay) |

### Task List

Not a permanent panel. Accessible via `master tasks` (CLI) or `/tasks` (TUI). Shown as modal overlay.

## CLI

Clean complement to TUI. Everything programmatically observable.

### Live Commands (via local socket)

Require a running master process.

| Command | Purpose |
|---|---|
| `master status` | Current state: active tasks, workers, sessions |
| `master send "<input>"` | Queue input from another terminal |
| `master cancel <task_id>` | Cancel an active task |
| `master inbox` | Show pending questions |

### Offline Commands (read SQLite directly)

Work without a running master.

| Command | Purpose |
|---|---|
| `master tasks` | List all tasks (active, queued, done) |
| `master stream` | Replay event stream |
| `master history` | Task execution history |
| `master audit` | Full event log with filters |
| `master experiences` | Browse recorded experiences |
| `master learnings` | Browse active/candidate learnings |

All commands support `--json` for programmatic consumption.

## Voice

Kept as a feature. Isolated as a clean input adapter.

- Voice → text → same input path as typed text
- No special voice state in core
- No system audio / TTS
- Questions displayed visually, answers spoken
- Voice mode changes inbox layout (vertical with letter codes), not data flow

## Deferred

- **Testing framework** — separate brainstorm for e2e regression suite
- **Formal definitions** — rigorous schemas for routing rules, status transitions, message type contracts
