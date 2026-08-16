# Hygiene System

Prevents resource leaks, detects stuck resources, diagnoses root causes,
and evolves cleanup policy through the experience/learning system.

Two entry points: background loop inside the orchestrator (every 60s) and
`master hygiene` CLI command for manual or external invocation. Same code,
two callers.

## Defensive Fixes

Source-level fixes that prevent leaks before they happen. Each is a
targeted change to an existing module.

| # | Gap | Module | Fix |
|---|---|---|---|
| 1 | Worker session leak on failure | `roles/worker.py` | Set `session_id` on the error-path `WorkerResult` so the planner can release it |
| 2 | Fire-and-forget planner tasks | `app.py` | Store `asyncio.Task` refs in a set; add a done-callback that logs unhandled exceptions and removes the ref |
| 3 | State machine not enforced | `roles/planner.py` | `_set_status()` checks `VALID_TASK_TRANSITIONS[old] contains new`; raises `ValueError` on invalid transition |
| 4 | Worker `session_id` never written to DB | `roles/worker.py` | `UPDATE workers SET session_id = ? WHERE id = ?` after acquiring the session |
| 5 | JSON parse failure in router loses input | `roles/master.py` | Catch `JSONDecodeError` in `_llm_fallback()`; fall back to inbox question "which project?" |
| 6 | Branches never deleted | `worktree/manager.py` | Add `git branch -D {branch}` after `git worktree remove` in `cleanup()` |
| 7 | Worktrees not cleaned on failure | `roles/planner.py` | Add `self._worktrees.cleanup(...)` to the `finally` block alongside session release |
| 8 | Inbox waiters dict leaks | `inbox/manager.py` | `_waiters.pop(card_id, None)` in `answer()` and on timeout in `wait_for_answer()` |

## Hygiene Service

Single `HygieneService` class. Runs every `interval` seconds as a
background `asyncio.Task` inside the orchestrator. Also callable directly
from the CLI.

```
HygieneService(store, bus, pool, worktrees, inbox, experiences, config)
  ├─ reap_sessions()
  ├─ diagnose_tasks()
  ├─ diagnose_workers()
  ├─ expire_inbox()
  ├─ clean_branches()
  ├─ clean_worktrees()
  ├─ prune_events()
  └─ prune_completed()
```

### reap_sessions

Kill sessions idle longer than `session_idle_timeout`. Health-check all
active sessions.

```
for each session row:
  if status == idle and age > session_idle_timeout:
    stop_server(pid) → DELETE row → emit hygiene_session_reaped
  if status == active:
    if not pid_alive(pid):
      DELETE row → emit hygiene_session_reaped
    elif not health_check(port):
      kill(pid) → DELETE row → emit hygiene_session_reaped
```

`pid_alive(pid)`: `os.kill(pid, 0)` — signal 0 checks existence without
killing.

`health_check(port)`: `GET /global/health` with 2s timeout.

### diagnose_tasks

Find tasks stuck in non-terminal states longer than `task_stuck_timeout`.
Diagnose root cause. Take action or ask the user.

| Check | Root cause | Action |
|---|---|---|
| Planner PID dead | `planner_crashed` | Inbox: retry / fail / ignore (rec: retry) |
| Planner health fails | `process_hung` | Inbox: kill+retry / fail / ignore (rec: kill+retry) |
| Recent events (< 5 min) | `still_working` | Extend timeout, no intervention |
| Pending inbox card | `awaiting_user` | Re-emit `? task : N questions waiting` in stream |
| No recent events, no inbox | `deadlock` | Inbox: kill+fail / retry / ignore (rec: kill+fail) |

**Before creating an inbox card**, check for an active learning with
matching `root_cause`. If a confirmed learning exists, auto-apply the
learned action and emit a stream event instead of an inbox card.

Inbox card format:

```
▶ hygiene: task "auth-refactor" stuck (1h 23m)
  Root cause: planner process crashed (PID 12345 not found)
  1. Action? (rec: a)
     a. Retry — re-queue and start fresh planner
     b. Fail — mark failed, clean up all resources
     c. Ignore — extend timeout by 1h
```

### diagnose_workers

Find workers stuck in `starting` or `running` longer than
`worker_stuck_timeout`.

| Check | Root cause | Action |
|---|---|---|
| Worker session PID dead | `session_crashed` | Mark worker failed, notify planner |
| Worker session health fails | `session_hung` | Kill session, mark worker failed, notify planner |
| Recent events for worker | `still_working` | Extend timeout |
| No recent events | `worker_deadlock` | Kill session, mark worker failed, notify planner |

Workers in `blocked` state are not diagnosed here — that is the planner's
responsibility during its escalation handling.

### expire_inbox

Expire unanswered inbox cards older than `inbox_expiry`.

```
UPDATE inbox SET status = 'expired'
WHERE status = 'pending'
AND julianday('now') - julianday(created_at) > inbox_expiry / 86400
```

Remove corresponding `_waiters` entries. Emit `hygiene_inbox_expired` per
card.

### clean_branches

Delete `m/*` branches for tasks in terminal states (`done`, `failed`,
`cancelled`).

```
git branch --list 'm/*' → parse task_id from branch name
for each branch:
  task = SELECT status FROM tasks WHERE id = task_id
  if task.status in (done, failed, cancelled) or task is NULL:
    git branch -D branch_name → emit hygiene_branch_cleaned
```

### clean_worktrees

Remove orphaned `.worktrees/` directories. Check for uncommitted changes
before removing.

```
for each dir in {project}/.worktrees/*:
  task_id = dir.name
  task = SELECT status FROM tasks WHERE id = task_id
  if task is NULL or task.status in (done, failed, cancelled):
    if git_status_dirty(dir):
      rescue_branch = "hygiene/rescued/{task_id}"
      git add -A in dir
      git commit -m "hygiene: rescue uncommitted work from {task_id}" in dir
      git branch rescue_branch HEAD in dir
      record experience (category: uncommitted_rescue, content: rescue_branch)
      emit hygiene_uncommitted_rescued
      stream: ▸ hygiene : rescued uncommitted work → branch {rescue_branch}
    git worktree remove --force dir
    emit hygiene_worktree_cleaned
```

### prune_events

Delete events older than `event_retention`.

```
DELETE FROM events
WHERE julianday('now') - julianday(timestamp) > event_retention / 86400
```

Emit `hygiene_events_pruned` with count.

### prune_completed

Delete task and worker rows in terminal states older than
`completed_retention`.

```
DELETE FROM workers WHERE task_id IN (
  SELECT id FROM tasks
  WHERE status IN ('done', 'failed', 'cancelled')
  AND julianday('now') - julianday(updated_at) > completed_retention / 86400
)

DELETE FROM tasks
WHERE status IN ('done', 'failed', 'cancelled')
AND julianday('now') - julianday(updated_at) > completed_retention / 86400
```

Emit `hygiene_completed_pruned` with counts.

## Policy

Hygiene policies are **config, not learned behavior**. The root causes
and responses are enumerable. The learning system can suggest config
changes, but policies are deterministic.

### Config

```toml
[hygiene.policy]
on_planner_crash = "retry"      # retry | fail | ask
on_process_hung = "kill"        # kill | ask
on_awaiting_user = "renotify"   # renotify | ask
on_deadlock = "fail"            # retry | fail | ask
on_uncommitted = "rescue"       # rescue | ask | preserve
```

- `retry` — re-queue the task, start a fresh planner
- `fail` — mark failed, clean up resources
- `kill` — kill the hung process, then apply `on_deadlock` policy
- `ask` — create inbox card with diagnosis + options
- `renotify` — re-emit the inbox question notification
- `rescue` — commit uncommitted changes to orphan branch, then clean
- `preserve` — leave the worktree untouched

### Application

When `diagnose_tasks()` or `diagnose_workers()` finds a stuck resource:

```
cause = diagnose(task)
action = config.hygiene.policy[cause]
if action == "ask":
  create inbox card with diagnosis + recommended action
else:
  apply(action)
  bus.emit(hygiene_auto_action, data={
    "task_id": task.id,
    "root_cause": cause,
    "action": action,
  })
```

### Learning integration

The learning system can *suggest* policy changes:

```
When the user responds "retry" to an "ask" inbox card 3+ times
for the same root cause:
  → inbox: "You always retry on planner crash. Set on_planner_crash = retry?"
  → User confirms → update config
```

Stream output for auto-actions:

```
▸ hygiene       : auto-retried auth (planner crash, policy)
```

## Safety Rules

Hygiene NEVER destroys work. Every action must be provably safe.

| Action | Safe when | Unsafe when | Guard |
|---|---|---|---|
| Kill session | PID is dead (OS check) | Process still running and assigned to active task | Check PID alive AND task terminal |
| Fail task | Planner PID dead AND no recent events | Task has events < 5 min old | Check last event timestamp |
| Remove worktree | No uncommitted changes AND task terminal | Dirty worktree | Always check `git status --porcelain` first |
| Delete branch | Fully merged into main AND task terminal | Branch has unmerged commits | Check `git branch --merged` |
| Expire inbox card | Card age > threshold AND no planner waiting | Planner is `await wait_for_answer()` | Check if any waiter exists |
| Prune events | Event age > retention | Events needed for active task recovery | Only prune events for terminal tasks |
| Archive task rows | Task done/failed/cancelled AND age > retention | Task has active workers or sessions | Check workers and sessions tables |

**If any guard fails → skip that resource, log why, move on.**

Uncommitted changes are always rescued to `hygiene/rescued/{task_id}` orphan
branches before cleaning. These branches are never auto-deleted — the user
must explicitly remove them after review.

## Startup Recovery Additions

Three additions to `StartupRecovery.scan()`:

### Session cleanup

```
for each row in sessions table:
  if not pid_alive(row.pid):
    DELETE row
    emit hygiene_session_reaped
```

Runs before `SessionPool.warmup()` so the pool starts clean.

### Task re-dispatch

Current recovery marks stuck tasks as `queued` but never starts planners
for them. Fix:

```
for each action in recovery_actions:
  if action.type == RESUME:
    task = fetch task from DB
    set status to queued
    create and start a planner for the task  ← NEW
```

### Uncommitted change detection

Before discarding a worktree:

```
if git_status_dirty(worktree_path):
  rescue to orphan branch hygiene/rescued/{task_id}
  record experience
  add to inbox: "task {id} had uncommitted changes → rescued to branch hygiene/rescued/{id}"
```

## Configuration

Add to `master.toml`:

```toml
[hygiene]
enabled = true
interval = 60
session_idle_timeout = 900
task_stuck_timeout = 3600
worker_stuck_timeout = 1800
inbox_expiry = 86400
event_retention = 604800
completed_retention = 604800
```

All timeouts in seconds. `enabled = false` disables the background loop
but `master hygiene` CLI still works.

## Event Types

Add to `EventType` enum:

| Event | Emitted by |
|---|---|
| `hygiene_session_reaped` | `reap_sessions()`, startup recovery |
| `hygiene_task_diagnosed` | `diagnose_tasks()` |
| `hygiene_worker_diagnosed` | `diagnose_workers()` |
| `hygiene_inbox_expired` | `expire_inbox()` |
| `hygiene_branch_cleaned` | `clean_branches()` |
| `hygiene_worktree_cleaned` | `clean_worktrees()` |
| `hygiene_events_pruned` | `prune_events()` |
| `hygiene_completed_pruned` | `prune_completed()` |
| `hygiene_uncommitted_rescued` | `clean_worktrees()`, startup recovery |
| `hygiene_auto_action` | `diagnose_tasks()`, `diagnose_workers()` |

## Stream Format

| Event | Format | Color |
|---|---|---|
| Sessions reaped | `▸ hygiene       : reaped 3 idle sessions` | dim |
| Branches cleaned | `▸ hygiene       : deleted 5 orphaned branches` | dim |
| Worktrees cleaned | `▸ hygiene       : removed 2 orphaned worktrees` | dim |
| Uncommitted rescued | `▸ hygiene       : rescued uncommitted work → branch hygiene/rescued/a3f2` | yellow |
| Events pruned | `▸ hygiene       : pruned 1,204 events older than 7d` | dim |
| Completed pruned | `▸ hygiene       : archived 8 completed tasks` | dim |
| Inbox expired | `▸ hygiene       : expired 2 unanswered inbox cards` | dim |
| Task diagnosed | `? hygiene       : task "auth" stuck — 1 question waiting` | yellow |
| Auto-action | `▸ hygiene       : auto-retried auth (planner crash, policy)` | cyan |

Dim events are suppressed if count is 0 (nothing to report = nothing in
stream).

## CLI

| Command | Mode | Description |
|---|---|---|
| `master hygiene` | offline | Full scan, reads SQLite, applies fixes |
| `master hygiene --live` | live | Sends scan command to running orchestrator via socket |
| `master hygiene --report` | offline | Shows current resource state without acting |
| `master hygiene --dry-run` | offline | Shows what would be cleaned without acting |

`--report` output:

```
Sessions:  4 active, 2 idle (oldest: 12m), 0 stale
Tasks:     2 running (oldest: 45m), 1 queued, 14 done
Workers:   3 running, 0 blocked, 8 done
Inbox:     1 pending (age: 2h), 0 expired
Branches:  6 active, 3 orphaned
Worktrees: 2 active, 1 orphaned (clean), 0 orphaned (dirty)
Events:    3,412 total, 0 beyond retention
```

## File Structure

```
src/master/
  hygiene/
    __init__.py
    service.py    — HygieneService class, background loop, CLI entry
    diagnosis.py  — stuck-task and stuck-worker diagnosis logic
    policy.py     — config-driven policy resolution
```
