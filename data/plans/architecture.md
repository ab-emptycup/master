# Master — Agent Orchestrator

## Vision

A self-running agent orchestrator that drives the conversation with the user — not the other way around. The user monitors a stream of decisions and speaks up only when something needs correction. The system improves itself over time by minimizing the need for human intervention.

## Core Principles

1. **Corrections are costly** — the system got it wrong
2. **Nudges are costly** — the system didn't try the right thing
3. **Turns are costly** — the system couldn't resolve autonomously
4. **Bootstrap its own development** — master manages its own repo alongside others
5. **Leverage existing effective prompts** — reuse what works from existing agent setups
6. **Independent project** — does not disturb any existing setup (Firstmate, etc.)

## Stack

| Component | Implementation | Communication |
|-----------|---------------|---------------|
| Master | Python asyncio process | — |
| Manager | Persistent OpenCode session | ACP protocol |
| Planner | Within manager session | Same ACP session |
| Worker | OpenCode session (per task) | ACP protocol |

Master is the only non-LLM component. Everything else is an OpenCode session.

## Architecture

```
Master (Python asyncio process)
├── Voice Input (whisper-stream subprocess)
├── Notification Stream (terminal UI — split: notifications + inputs)
├── ACP Client (manages all OpenCode sessions)
│
├── Manager: master (OpenCode session via ACP, on-demand)
│     ├── Planner (within this session)
│     ├── Worker 1 (OpenCode session via ACP)
│     └── Worker 2 (OpenCode session via ACP)
│
├── Manager: podium (OpenCode session via ACP, on-demand)
│     ├── Planner (within this session)
│     ├── Worker 1 (OpenCode session via ACP)
│     └── Worker 2 (OpenCode session via ACP)
│
├── Backlog Store (data/backlogs/*.md)
├── Preference Store (data/preferences/*/)
└── Meta Learning Store (data/meta/)
```

## Roles

### Master (Python process)

The orchestrator. Does not hold deep project-level context.

**Responsibilities:**
- Spawn and manage manager OpenCode sessions via ACP
- Multiplex manager notification queues into a single user-facing stream
- Capture user voice input (whisper-stream) and route to the appropriate manager
- Classify user input as meta (system-level) or project-scoped
- Batch notifications over time — each user turn = set of concise decision snippets
- Present split terminal UI: notifications panel + pending inputs panel
- Manage self-restart when own source code changes
- Maintain meta learning store (how the orchestrator itself should behave)

**Does not do:**
- Make project-level decisions
- Read or understand code in managed repos
- Hold worker output in its context

### Manager (Persistent OpenCode session via ACP)

One per project/repo. On-demand: spins up when work is queued, winds down when idle.

**Responsibilities:**
- Hold full project context — understands the repo's patterns, conventions, history
- Decompose work into tasks (planner role within its session)
- Spawn and supervise workers via ACP
- Read worker output (walls of text OK — manager is an LLM session)
- Compress worker output into small notifications for master's queue
- Make autonomous decisions within its project scope
- Approve and start self-discovered work without master approval
- Maintain project-scoped preferences (coding patterns, review preferences, testing approach)
- Populate the project backlog (alongside user voice input)

**Queue model:** The manager multiplexes a queue of exchanges with its workers. When workers need input or complete work, the manager processes these, decides action, and enqueues a notification to master.

**Notification contract with master:** Each notification is a small, compressed message:
- What happened (decision made, task completed, blocker hit)
- What the manager decided to do about it
- Whether user input is needed (notification vs input)

### Worker (OpenCode session via ACP, dynamic)

Spawned per task, destroyed when done. Configurable max per manager (default 2).

**Responsibilities:**
- Execute a specific task (implement feature, fix bug, investigate issue)
- Work in its project's repo with full tool access
- Produce output (can be verbose — manager handles it)

**Lifecycle:**
1. Manager creates task → master spawns OpenCode session via ACP
2. Manager sends task brief to worker session
3. Worker executes, produces output
4. Manager reads output, compresses, notifies master
5. If worker needs input → manager either handles it or escalates to master → user
6. Task complete → session destroyed

## Information Flow

### Compression at each level

```
Worker output (verbose, full code diffs, logs, explanations)
    ↓ Manager compresses
Manager notification (1-2 sentences: what happened, what was decided)
    ↓ Master batches
User stream (timestamped list of compressed notifications)
```

### Message types to user

- **Notifications** — passive. "podium: migrated auth to SvelteKit 5 runes pattern"
- **Inputs** — require response. "master: podium manager needs to know: should auth redirect to /login or /dashboard after signup?"

### Conversation direction

Default: **Master → User** (master prompts, user responds via voice)
Exception: **User → Master** (voice interrupts for new tasks, changes, corrections)
Both directions non-blocking — voice input doesn't pause notification stream.

### Input routing

User voice input → whisper-stream → transcription → master classifies and routes.

**Classification approach** (master is Python, no direct LLM access):
- Keyword matching: explicit project names ("podium", "master") → that manager
- Context-based default: if no project named → route to the manager that last sent a notification (most likely the relevant one)
- Meta keywords: "system", "notifications", "too much", "stop" → meta learning loop
- Ambiguous input → master asks user to clarify (rare, since context default handles most cases)

**Route targets:**
- **Meta input**: "you're notifying me too much" → master's meta learning loop
- **Project input**: "use SvelteKit for that, not React" → routed to relevant manager
- **New task**: "fix the login bug on podium" → master creates backlog entry, routes to podium manager
- **Correction**: "no, don't do that" → master routes to the manager that last notified

## User Interface

### Terminal output (split layout)

```
┌─────────────────────────────────────────────────────┐
│ NOTIFICATIONS                                        │
│ 10:03 [master]  manager:podium started               │
│ 10:04 [podium]  planning: 3 tasks from backlog       │
│ 10:05 [podium]  worker:1 spawned → fix-login-bug     │
│ 10:06 [podium]  worker:2 spawned → update-analytics  │
│ 10:08 [master]  manager:master started (self-dev)    │
│ 10:12 [podium]  worker:1 done. fixed null check in   │
│                 auth.ts, PR ready                     │
│ 10:15 [podium]  decision: merged fix-login-bug to    │
│                 main (tests pass, no conflicts)       │
│                                                      │
├─────────────────────────────────────────────────────┤
│ PENDING INPUTS                                       │
│ → [podium] auth redirect after signup: /login or     │
│   /dashboard?                                        │
│ → [master] restart needed — src/master/core changed. │
│   approve?                                           │
└─────────────────────────────────────────────────────┘
```

Start plain (scrolling text), add richness later. Explore herdr integration for tab/pane management.

### Voice input (always-on)

- whisper-stream (whisper.cpp 1.9.2, Metal GPU) as subprocess
- Continuous mic capture with VAD (voice activity detection)
- Transcribed utterances queued into asyncio queue
- Master processes queue asynchronously — never blocks notification stream
- GGML model required (downloaded from HuggingFace)

### Session seizability

Every OpenCode session runs via `opencode serve` on a unique port. The user can:
1. See all active sessions: `master sessions`
2. Attach to any session: `opencode attach <url>`
3. Directly control the worker/manager from their own terminal
4. Detach and return control to master — no disruption

This is non-destructive: master's ACP connection continues alongside the user's attached TUI.

## Self-Improvement

### Performance metric

Minimize user interventions over time. Each intervention is categorized:
- **Correction** — system got it wrong. Strongest negative signal.
- **Nudge** — system didn't try the right approach. Medium signal.
- **Extra turn** — system couldn't resolve autonomously. Weak but cumulative signal.

### Two learning loops

**Meta loop** — stored in `data/meta/`
- How the orchestrator itself operates
- Notification conciseness thresholds
- Escalation vs autonomous decision boundaries
- Batching frequency and grouping strategy
- When to interrupt the user vs queue silently

**Project loop** — stored in `data/preferences/<project>/`
- Code patterns, conventions, architecture decisions
- Review preferences (what to check, what to skip)
- Testing approach (which tests, when to run)
- Deployment workflow
- Branch strategy

### Scoped preference storage

Preferences are scoped to `(agent role) × (project)`:

```
data/preferences/
├── master/              # Master's global preferences
├── podium/
│   ├── manager.md       # Manager preferences for podium
│   ├── planner.md       # Planner preferences for podium
│   └── worker.md        # Worker preferences for podium
└── master-repo/
    ├── manager.md
    ├── planner.md
    └── worker.md
```

Each scope accumulates independently. Radical changes → notify user. Routine changes → happen silently. Preferences are injected into the relevant OpenCode session's system prompt on session creation.

### Learning mechanism

When user provides a correction or nudge:
1. Master classifies: meta or project-scoped
2. Routes to appropriate learning store
3. Updates the relevant preference file
4. If radical (changes a fundamental approach) → notifies user of the change
5. If routine (adds a convention) → applies silently
6. On next session creation for that scope, updated preferences are included

## Work Tracking

### Backlog storage

```
data/backlogs/
├── master.md            # Tasks for the master repo itself
└── podium.md            # Tasks for podium
```

Markdown-backed, tasks-axi pattern. Each backlog supports:
- States: queued, started, done, failed
- Blocking/holding relationships
- Task kinds (feature, bug, investigation)
- Priority (user-initiated always preempts system-discovered)

### How work enters the system

1. **User voice**: "fix the login bug on podium" → master creates backlog entry → routes to podium manager
2. **Manager discovery**: manager analyzes code, finds issues → creates backlog entries → can start work autonomously (manager approves, no master approval needed)
3. **Manual backlog edit**: user edits backlog files directly

### Task execution flow

```
Backlog entry (queued)
  → Manager picks up (started)
    → Manager plans: decomposes into sub-tasks if needed
      → Master spawns worker session(s)
        → Manager sends task brief to worker
          → Worker executes
            → Manager reads output, compresses, notifies
              → Backlog entry updated (done)
```

### Branch and worktree management

- Each task gets its own branch
- Worktrees for parallel work in the same repo
- Manager tracks branches and their relationship to backlog entries
- Batches related changes where possible

## Self-Bootstrapping

Master manages its own development as one of its projects.

### Restart mechanism

1. watchdog monitors `src/master/` for file changes
2. On change: master saves state to disk (active sessions, queues, pending inputs)
3. `os.execv(sys.executable, [sys.executable] + sys.argv)` — in-place restart
4. On startup: read saved state, reconnect to existing OpenCode sessions via ACP
5. Resume notification stream where it left off

### Bootstrap flow

The system builds itself:
1. Master starts with minimal functionality
2. Master manages its own repo as a project (manager: master-repo)
3. Workers make changes to master's source code
4. watchdog detects changes → master restarts with new code
5. Repeat — each cycle adds capability

### Restart safety

- Manager sessions persist across master restarts (they're independent OpenCode processes)
- Worker sessions persist too — master reconnects via ACP URLs
- State serialized to `data/state/` on shutdown, restored on startup
- Pending user inputs are preserved
- Notification history is preserved (append-only log)

## Project Layout

```
master/
├── src/master/
│   ├── __init__.py
│   ├── __main__.py          # Entry point: `python -m master`
│   ├── config.py            # TOML config loading and validation
│   ├── core/
│   │   ├── loop.py          # Main event loop
│   │   ├── models.py        # Shared data models and enums
│   │   ├── queue.py         # Notification queue, multiplexing
│   │   ├── restart.py       # Self-restart via os.execv
│   │   ├── router.py        # Input classification and routing
│   │   └── state.py         # State serialization/restoration
│   ├── harness/
│   │   ├── acp.py           # OpenCode ACP client
│   │   ├── manager.py       # Manager session orchestration
│   │   ├── router.py        # Harness-level message routing
│   │   ├── session.py       # Session lifecycle management
│   │   └── worktree.py      # Git worktree isolation for workers
│   ├── voice/
│   │   ├── capture.py       # whisper-stream subprocess, VAD, transcript merge
│   │   ├── queue.py         # Voice input transcription queue
│   │   └── turns.py         # Draft composition and endpoint detection
│   ├── tracking/
│   │   ├── backlog.py       # Markdown backlog read/write
│   │   └── tasks.py         # Task state machine
│   ├── learning/
│   │   ├── meta.py          # Meta learning loop
│   │   ├── project.py       # Project learning loop
│   │   └── preferences.py   # Scoped preference management
│   └── ui/
│       ├── layout.py        # Split layout (notifications + inputs)
│       ├── stream.py        # Notification stream renderer
│       └── tui.py           # Textual TUI application
├── data/
│   ├── backlogs/            # Per-project backlog markdown files
│   ├── preferences/         # Per-scope preference files
│   ├── meta/                # System-level learning data
│   └── state/               # Serialized state for restart recovery
├── master.toml
├── pyproject.toml
└── README.md
```

## OpenCode ACP Integration

### Session lifecycle

1. **Spawn manager**: `opencode serve --port <port>` → returns ACP endpoint URL
2. **Connect**: master's ACP client connects to the endpoint
3. **Initialize**: send system prompt with role definition + project preferences
4. **Communicate**: send messages (task briefs, worker output), receive responses (notifications, decisions)
5. **Teardown**: when manager idles → graceful shutdown of OpenCode session

### Worker management

Workers are spawned by master. Master is the message bus — all manager ↔ worker communication flows through master's ACP client. Managers cannot directly talk to workers.

1. Manager requests worker: "I need a worker for task X" (via ACP message to master)
2. Master spawns `opencode serve --port <port>` for the worker
3. Manager sends task brief → master relays to worker via ACP
4. Worker produces output → master relays to manager via ACP
5. Manager compresses output → sends notification to master's queue
6. Task complete → master tears down worker session

This relay model keeps master as the single control plane. It can track all messages, manage session lifecycle, and maintain the notification stream without managers needing to know about ACP infrastructure.

### Session seizability

```
$ master sessions
PORT    ROLE      PROJECT   TASK              STATUS
4001    manager   podium    —                 idle
4002    worker    podium    fix-login-bug     busy
4003    worker    podium    update-analytics  busy
4004    manager   master    —                 planning

$ opencode attach http://localhost:4002
# User now has direct TUI control of worker:podium:fix-login-bug
# Master's ACP connection is unaffected
# Ctrl-C to detach, return control to master
```

## MVP: First Projects

### Phase 1: Core loop
- Master process with basic event loop
- Single manager session (OpenCode via ACP)
- Single worker session
- Text input (keyboard), plain text notification output
- No voice, no learning, no backlog

### Phase 2: Full single-project
- Manager for podium project
- Planner within manager
- Dynamic workers (up to 2)
- Backlog management
- Split layout UI
- Session seizability

### Phase 3: Self-bootstrap
- Add manager for master repo
- Self-restart via watchdog
- State serialization/restoration
- Preference learning (start with project loop)

### Phase 4: Voice + multi-project
- whisper-stream voice input
- Meta learning loop
- Multiple managers running in parallel
- Input routing (meta vs project)

### Phase 5: Maturity
- Herdr integration for UI
- Notification format refinement
- Cross-project coordination
- Additional harness support (Claude Code, Codex)
