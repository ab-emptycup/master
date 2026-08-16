# Architecture

Master is a Python control plane for OpenCode agents. It routes user input, persists work, and
coordinates project managers, planners, and workers.

## System Flow

```text
User input
    |
    v
Input queue -> Master router -> Answer or structured routes
                                  |
                                  v
                         Project manager
                                  |
                                  v
                              Planner
                                  |
                                  v
                    Workers in Git worktrees
                                  |
                                  v
                      Review and integration
```

## Components

### Python control plane

Python is authoritative for runtime state. It owns input handling, task lifecycle, scheduling,
concurrency, pending questions, repository operations, notifications, and recovery.

### Master router

The router is a persistent OpenCode conversation that interprets input using a live runtime
snapshot. It can answer directly, ask for clarification, or return structured actions. Python
validates every decision before applying it.

See [Router](router.md) for the routing contract and lifecycle.

### Project manager

Each configured project has an on-demand persistent manager. The manager understands project
context, supervises tasks, reviews worker results, and coordinates integration.

### Planner

A planner is created for one task. It receives a bounded project snapshot and decomposes the task
into independent worker briefs. It has no file or command access.

### Workers

Workers implement briefs with full development tools. Each worker normally runs in an isolated Git
worktree and branch, preventing concurrent tasks from modifying the same checkout.

### OpenCode sessions

Agents communicate through the `opencode serve` HTTP API on local TCP ports. A serve process can
host multiple conversations, although Master currently creates one conversation per process handle.

## Task Lifecycle

1. The router turns input into a validated task route.
2. Python persists the task before execution.
3. The project manager asks a planner for worker briefs.
4. Workers implement briefs concurrently within configured limits.
5. The manager reviews results and integrates accepted branches.
6. Python records the final task state and publishes notifications.

## Safety and Recovery

- Runtime state is written atomically.
- Notifications use append-only JSONL history.
- Route effects are journaled to avoid duplicate actions after interruption.
- Repository operations are serialized and verified.
- Dirty checkouts require an explicit commit, stash, hold, or cancel decision.
- Session and worker state is reconciled after restart.

## Key Files

- `src/master/core/loop.py`: application lifecycle and orchestration
- `src/master/harness/router.py`: Master routing contract
- `src/master/harness/manager.py`: managers, planners, and workers
- `src/master/harness/session.py`: OpenCode process and session lifecycle
- `src/master/harness/worktree.py`: worker isolation
- `src/master/core/queue.py`: notification history
