# Master Reliability, Intelligence, and Observability

## Goal

Make Master safer around uncommitted work, more capable of answering questions, quieter during normal operation, and easier to inspect from both the TUI and another terminal.

## Scope

This plan covers:

- Dirty base-repository handling and stash restoration
- Worker branch freshness and retained-branch recovery
- A tool-enabled, context-rich Master LLM
- Direct answers to status and orchestration questions
- Concise stream output with detail available on demand
- External live monitoring
- Adaptive multiline input
- Safer source-change restarts
- Feature-level regression tests for these changes

The broader test-suite and end-to-end testing redesign is intentionally deferred to a separate plan.

## Current Architecture

Master is a Python asyncio orchestrator backed by several OpenCode sessions:

- `MasterLLMRouter` is a persistent OpenCode session that interprets user input. It currently has tools disabled, receives a limited runtime snapshot, and is recycled every 100 routes.
- Each project has a persistent, tool-enabled manager OpenCode session.
- Planners are separate, task-scoped, tool-disabled OpenCode sessions.
- Workers are task-scoped, tool-enabled OpenCode sessions running in Git worktrees.
- Python remains authoritative for task persistence, scheduling, pending inputs, session lifecycle, and destructive controls.

The existing architecture document is stale where it says Master has no LLM and planners run inside manager sessions. Update it as part of this work. The implementation depends on OpenCode structured output and native compaction; use `>=1.18.16` as the supported baseline and have `master doctor` feature-detect the required request/response capabilities.

## 1. Dirty Repository Gate

### Required Flow

When a new task targets a dirty base repository:

1. Persist and visibly queue the task.
2. Detect dirty state immediately after queueing and before planning or worker dispatch.
3. Persist a repository gate and derive the task's `held` status from that gate.
4. Show one pending input for the repository:
   - Commit changes
   - Stash changes
   - Hold task
   - Cancel task
5. Perform no repository mutation, planning, or worker dispatch until the user answers.

The scheduler must recheck cleanliness immediately before planning and dispatch so changes made after initial task creation cannot bypass the gate. Keep held tasks in `TaskState.QUEUED`; do not overload the existing `Task.holds` field, which represents reverse dependency links. `Backlog.eligible()` must exclude task references attached to an unresolved repository gate.

### One Prompt Per Repository

Only one actionable dirty-repository prompt may exist for the same repository state. Additional tasks targeting that repository are visibly queued and attached to the existing gate rather than producing duplicate questions.

The prompt lists affected tasks. The first task is the prompt's current task. A plain `cancel` cancels that current task; `cancel <task-id>` targets another affected task. If blocked tasks remain, the prompt is updated around the next task instead of disappearing.

### Direct Responses

The user addresses pending inputs by typing a direct response in the main input:

- `commit`
- `stash`
- `hold`
- `cancel`
- Natural language such as `stash the master changes`

When only one pending input matches, the response resolves it directly. With multiple possible targets, the Master uses project/task context and asks one clarification rather than guessing. Add `/answer <pending-id> <response>` as a deterministic fallback. `master send` follows the same behavior.

### Commit

Selecting Commit creates an internal repository-maintenance task for the relevant project manager. For the Master repository, this is handled by the Master project manager.

The manager:

- Reviews the complete pending diff with tools
- Groups related changes into appropriate logical, squashed commits
- Uses normal descriptive commit messages rather than generated WIP messages
- Does not rewrite existing committed history
- Runs under the repository lock
- Reports failures without releasing the dirty gate

This action runs directly through the manager because a worker worktree cannot safely be created from a dirty base. Once the manager commits successfully, all tasks attached to that repository gate are re-evaluated.

### Stash

Selecting Stash:

- Stashes tracked and untracked changes only after explicit approval
- Handles nested repositories/submodules in a defined order
- Persists the full immutable stash object reference for every affected repository
- Associates the stash set with the repository gate and affected tasks
- Releases eligible tasks after verifying the base is clean

Do not hide the stash record or rely on a short hash embedded only in a notification.

### Hold

Selecting Hold keeps affected tasks queued and blocked. Master periodically rechecks the repository and automatically releases the gate when it becomes clean. It does not repeatedly prompt for the same dirty-state fingerprint.

### Cancel

Selecting Cancel transitions the targeted newly queued task to a new terminal `TaskState.CANCELLED` before any planning or worker work begins. Preserve it in the backlog for audit history. Other tasks sharing the gate remain held and visible.

## 2. Stash Restoration

After explicitly stashed work is no longer needed for task isolation:

1. Wait until the repository has no active workers, waiting tasks, manager integration, or other repository mutation in progress.
2. Show a pending input offering to restore the saved changes now or keep them stashed.
3. Apply the exact persisted stash objects under the repository lock.
4. Verify the resulting worktree before dropping any stash entry.
5. If restoration conflicts, preserve the stash, report the conflict clearly, and leave resolution to the user or manager.

Restoration is a serialized repository action, not an incidental side effect of worker cleanup.

## 3. Worker Branch Freshness

Every worker record must store the base commit used to create its worktree.

Before manager review or integration:

1. Acquire the repository lock.
2. Read the latest base branch commit.
3. If the worker branch is stale, rebase it onto the latest base.
4. Let the manager inspect and resolve conflicts when safe.
5. Escalate only conflicts that require a user decision.
6. Integrate only after the branch is current and final checks pass.

This applies when the base advances because of a dirty-change commit, another task integration, or an external user commit.

## 4. Retained Worker Recovery

`recovered N retained worker branches` currently means no live worker session was reconnected, but persisted session data still names a worker branch or worktree. Stale records can incorrectly trigger this path.

Change recovery to:

- Verify that the branch exists before treating it as recoverable
- Verify worktree existence and ownership rather than silently falling back to the base directory
- Clear branch/worktree fields after successful integration and cleanup
- Remove terminal session records that no longer represent recoverable work
- Preserve genuine unmerged branches and send them to manager review
- Represent recovery as a stable internal event, with meaningful detail available through status and monitoring

Routine recovery mechanics remain hidden from the normal stream unless they require input or fail.

## 5. Tool-Enabled Master LLM

Do not create a separate Master assistant. Evolve the existing persistent Master OpenCode session into the intelligent Master interface.

### Tools

- Start the Master session with an explicit tool policy instead of the current all-or-nothing `allow_tools` boolean.
- Initially allow `read`, `glob`, and `grep` across configured project roots and the Master data directory, while denying secrets such as `.env` files.
- Supply live Git, task, manager, worker, session, gate, and event state through the Python status service; the Master cannot directly inspect other OpenCode servers.
- Deny edit, shell, subagent, question, and network tools in the routing session. Implementation work still routes to a project manager or worker.
- Keep Python authoritative for queue mutations, scheduling, pending-input resolution, and destructive controls.
- Require validated router output before Python performs those actions.
- Continue requiring explicit slash commands or pending-input confirmation for destructive orchestration controls.

### Context

Each input includes a richer authoritative snapshot containing:

- Projects and aliases
- Queued, held, active, waiting, completed, and failed tasks
- Manager phase and current activity
- Worker assignments, status, base and worker revisions, token count, activity time, and concise session tails
- Pending inputs and repository gates
- Recent significant categorized events
- Voice state and last active project

Do not inject the entire raw stream into every prompt. Recent significant events provide immediate context; tools provide older or deeper detail on demand.

### Routing and Answers

The Master session may:

- Route tasks, feedback, answers, controls, and project-specific work
- Answer general questions directly
- Answer orchestration, task, manager, and worker questions after using tools when useful
- Return both an answer and validated routes when one user message requires both

Replace per-route conversational responses with one top-level answer field that may coexist with validated routes. Use OpenCode JSON-schema structured output rather than parsing arbitrary text. Do not add a second conversational session.

### Memory

Remove the fixed 100-route recycle behavior. Use OpenCode's native rolling context compaction rather than a second Python summarizer:

- Retain recent exchanges verbatim
- Compact older conversation while anchoring settled decisions
- Keep current runtime state authoritative over remembered state
- Start a replacement session only for unrecoverable failure, explicit clear, failed compaction/context overflow, or prompt/tool-policy version migration

## 6. Status and Detail Access

Detailed information must be accessible without filling the main stream.

### Natural Language

Users can ask questions such as:

- `What is the master manager doing?`
- `Why is this task held?`
- `What progress has worker 2 made?`
- `Are any branches waiting to be integrated?`

The Master answers through the LLM using current context and tools.

### Deterministic Status

Add deterministic status commands backed by the same structured status service:

- `/status`
- `/status <project>`
- `/status task <task-id>`
- `/status manager <project>`
- `/status worker <worker-id>`

The queue pane should continue to show concise live state and worker activity without requiring stream notifications.

## 7. External Monitoring

Add a read-only `master monitor` command.

Default behavior:

1. Print a current snapshot of projects, managers, tasks, workers, pending inputs, and repository gates.
2. Follow new categorized events and runtime progress until interrupted.
3. Continue working across Master process restarts by reading durable state and notification files.

Options:

- `--project <name>`
- `--task <task-id>`
- `--json`
- `--no-follow`
- `--internal`

JSON follow mode emits versioned NDJSON. Filters apply to both the initial snapshot and followed events. Monitoring must not mutate state or attach interactively to OpenCode sessions.

Keep `master sessions` and `opencode attach` for direct session inspection and intervention.

## 8. Stream Event Model

Replace message-text regular expressions as the primary event classifier with a stable event category on notifications.

Initial categories should distinguish:

- User input and Master answers
- Required input
- Decisions
- Task lifecycle
- Completion and failure
- Worker progress
- Repository state
- Recovery
- System lifecycle
- Internal diagnostics

Persist categories in notification JSON with backward-compatible loading for older records.

### Default Presentation

The main stream shows:

- User input and Master answers
- Required inputs
- Material decisions and blockers
- Failures
- One concise task completion summary

Routine queue, planning, worker, recovery, and system-lifecycle updates are hidden by default but remain persisted and available through status and `master monitor`.

Add:

- `show_task_updates = false` in configuration
- `/stream tasks on`
- `/stream tasks off`

The runtime toggle is persisted as a user preference and overrides the configured default without rewriting `master.toml`.

`/clear-stream` becomes presentation-only: persist a `stream_hidden_before` timestamp and hide earlier events from TUI replay. Do not delete `notifications.jsonl`, because monitoring and diagnostics depend on durable categorized events. Event retention/rotation is a separate future concern.

## 9. Source-Change Restart

`source changed` means `SourceWatcher` detected a Python file addition, removal, or modification under `src/master` and requested a process replacement so self-development changes take effect.

Change the flow to:

- Track and report the changed paths as a categorized system-lifecycle event
- Restart automatically when no work is active
- When any Master, manager, planner, or worker OpenCode request or repository action is active, show one coalesced pending input:
  - Restart now
  - Restart when idle
  - Cancel this restart
- Coalesce further source changes into the same pending restart
- Persist state before replacement
- Reconnect live OpenCode sessions after replacement
- Validate retained branch records before recovery

The routine source-change message remains hidden from the normal stream unless it becomes a pending decision or restart fails.

`Restart now` means restart at the next safe repository checkpoint. Never interrupt stash, restore, rebase, integration, or worktree metadata mutation. It may interrupt an active LLM request, so the prompt must describe it as interruptive.

## 10. Adaptive Text Input

Replace the main-tab single-line `Input` with a `TextArea`-based composer that behaves like a single-line input initially.

- Initial visual height is one line
- Long text wraps naturally at the available width
- The box grows as wrapped or explicit lines are added
- `Enter` submits
- `Shift+Enter` inserts a newline
- Growth is capped at 10 terminal rows, after which the composer scrolls internally
- Submission preserves internal newlines end to end
- Existing voice-draft behavior and the `vv` shortcut continue to work
- The input returns to one-line height after submission or clearing

## 11. Durable State Contract

Increment `RuntimeState.version` from 7 to 8. Add explicit models instead of encoding state in notification text or historical session records.

### Shared References and Enums

```python
@dataclass(frozen=True, slots=True)
class TaskRef:
    project: str
    task_id: str

class RepositoryGateStatus(StrEnum):
    AWAITING_DECISION = "awaiting_decision"
    HELD = "held"
    ACTION_RUNNING = "action_running"
    BLOCKED = "blocked"
    RELEASED = "released"

class PendingInputKind(StrEnum):
    TASK_QUESTION = "task_question"
    ROUTE_CLARIFICATION = "route_clarification"
    REPOSITORY_GATE = "repository_gate"
    STASH_RESTORE = "stash_restore"
    RESTART = "restart"
    CONTROL_CONFIRMATION = "control_confirmation"

class PendingInputStatus(StrEnum):
    OPEN = "open"
    RESOLVING = "resolving"
    RESOLVED = "resolved"

class RepositoryActionKind(StrEnum):
    COMMIT_DIRTY = "commit_dirty"
    STASH = "stash"
    RESTORE_STASH = "restore_stash"
    REBASE = "rebase"
    INTEGRATE = "integrate"
    CLEANUP = "cleanup"

class RepositoryActionStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_MANAGER = "waiting_manager"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"
```

### Repository Gate

```python
@dataclass(slots=True)
class RepositoryGate:
    id: str
    checkout_id: str
    lock_id: str
    root_path: str
    dirty_fingerprint: str
    status: RepositoryGateStatus
    task_refs: tuple[TaskRef, ...]
    current_task_ref: TaskRef
    pending_input_id: str | None
    action_id: str | None
    last_error: str | None
    created_at: str
    updated_at: str
```

`checkout_id` is the canonical base-checkout root path and keys dirty state and gates. `lock_id` is the canonical resolved Git common-directory path and keys repository mutation locks. Multiple configured projects pointing at the same checkout share a gate; separate linked worktrees have separate gates but share a mutation lock. Compute `dirty_fingerprint` from sorted recursive checkout identities plus `git status --porcelain=v1 -z --untracked-files=all`, excluding `.opencode/goals/**` consistently with current behavior.

### Typed Pending Input

```python
@dataclass(slots=True)
class PendingInput:
    id: str
    kind: PendingInputKind
    status: PendingInputStatus
    prompt: str
    options: tuple[dict[str, str], ...]
    allows_free_text: bool
    project: str | None
    task_refs: tuple[TaskRef, ...]
    checkout_id: str | None
    context_id: str | None
    current_task_ref: TaskRef | None
    original_request: str | None
    input_source: str | None
    notification_id: str | None
    revision: int
    claimed_response: str | None
    last_error: str | None
    created_at: str
    updated_at: str
    expires_at: str | None
```

Notifications display pending inputs but are no longer their authoritative storage. Pending IDs remain stable; every presentation update appends a new notification with a new notification ID, `pending_id`, monotonically increasing `pending_revision`, and `supersedes_notification_id`. Typed inputs do not expire by default; voice route clarifications may retain their configured expiry.

Claim and persist a pending input as `RESOLVING` before starting its action. Mark it `RESOLVED` only after verified success. On failure, restore it to `OPEN`, preserve its gate or task, and record `last_error`. Status and the pending panel show only open/resolving records; bound resolved records with the input journal retention policy.

Runtime state and append-only notifications cannot be committed atomically. For every prompt create/update, preallocate the new notification ID, increment `PendingInput.revision`, set `notification_id`, and save runtime state first; then append the notification carrying the same pending ID/revision and supersession ID. On startup, append any missing current notification and suppress historical required-input events whose revision is older than runtime state or whose pending record is resolved. An appended orphan notification that never became current is ignored by pending/status views. Apply the same state-first ordering when resolving a prompt, followed by a decision/failure event.

### Repository Action Journal

```python
@dataclass(slots=True)
class RepositoryAction:
    id: str
    kind: RepositoryActionKind
    status: RepositoryActionStatus
    checkout_id: str
    participant_lock_ids: tuple[str, ...]
    owner_session_record_id: str | None
    gate_id: str | None
    task_refs: tuple[TaskRef, ...]
    payload: dict[str, object]
    result: dict[str, object]
    error: str | None
    created_at: str
    updated_at: str
```

Persist an action before any Git mutation and update it at every externally visible boundary. Acquire all participant locks in sorted canonical order and release them in reverse order. Startup reconciliation inspects any `QUEUED`, `RUNNING`, `WAITING_MANAGER`, or `INTERRUPTED` action before task scheduling resumes. `SUCCEEDED`, `FAILED`, and `CANCELLED` are terminal and retained with the bounded input/action audit history. Verification of actual Git state, not the previous process's last message, determines whether to resume, complete, cancel, or fail the action.

### Stash Ownership

```python
class StashSetStatus(StrEnum):
    STASHING = "stashing"
    STASHED = "stashed"
    PARTIAL = "partial"
    AWAITING_RESTORE = "awaiting_restore"
    RESTORING = "restoring"
    RESTORED = "restored"
    KEPT = "kept"
    CONFLICTED = "conflicted"

@dataclass(slots=True)
class StashEntry:
    repository_path: str
    relative_path: str
    stash_oid: str
    durable_ref: str
    pre_stash_fingerprint: str
    status: str
    error: str | None

@dataclass(slots=True)
class StashSet:
    id: str
    gate_id: str
    checkout_id: str
    task_refs: tuple[TaskRef, ...]
    status: StashSetStatus
    entries: tuple[StashEntry, ...]
    pending_input_id: str | None
    created_at: str
    updated_at: str
```

Store full object IDs and create owned refs such as `refs/master/stashes/<set-id>/<index>` so Git garbage collection cannot remove the objects. Never infer ownership from the latest `refs/stash` value.

### Worker Artifacts

Session records describe OpenCode processes; worker artifacts describe Git work that may survive those processes.

```python
class WorkerArtifactStatus(StrEnum):
    ACTIVE = "active"
    AWAITING_REVIEW = "awaiting_review"
    REBASING = "rebasing"
    CONFLICTED = "conflicted"
    INTEGRATED = "integrated"
    RETAINED = "retained"
    CLEANING = "cleaning"
    CLEANED = "cleaned"
    LOST = "lost"

@dataclass(slots=True)
class WorkerArtifact:
    id: str
    project: str
    task_id: str
    session_record_id: str | None
    checkout_id: str
    lock_id: str
    worktree_path: str
    branch: str
    base_ref: str
    original_base_sha: str
    current_base_sha: str
    head_sha: str | None
    status: WorkerArtifactStatus
    assignment: str
    error: str | None
    created_at: str
    updated_at: str
```

Add `artifact_id`, `base_ref`, `base_sha`, `system_prompt_version`, `tool_policy_version`, `latest_input_tokens`, `latest_output_tokens`, `latest_cache_read_tokens`, `latest_cache_write_tokens`, and `latest_context_tokens` to `SessionRecord`. These latest-turn fields are distinct from cumulative `token_count`. Accumulate `token_count` only when the usage belongs to a task-attributed `Role.WORKER` session (`session.role is Role.WORKER` and `session.task_id is not None`). Never add planner or Master/router usage to task token totals. Add `base_sha` to `PlanningRecord`; a base advance invalidates a ready plan.

### Other Runtime Fields

Add these version-8 fields:

```text
input_records: dict[input_id, InputRecord]
pending_inputs: dict[pending_id, PendingInput]
repository_gates: dict[checkout_id, RepositoryGate]
repository_actions: dict[action_id, RepositoryAction]
stash_sets: dict[stash_set_id, StashSet]
worker_artifacts: dict[artifact_id, WorkerArtifact]
manager_activity: dict[project, ManagerActivity]
restart_request: RestartRequest | null
stream_show_task_updates: bool | null
stream_hidden_before: RFC3339 timestamp | null
```

Persist manager phase, current task, planned worker count, per-task activity, and update time so an external monitor does not depend on in-memory `ProjectManager` fields.

```python
class ManagerPhase(StrEnum):
    IDLE = "idle"
    PROCESSING_INPUT = "processing_input"
    PLANNING = "planning"
    WORKING = "working"
    REVIEWING = "reviewing"
    INTEGRATING = "integrating"
    WAITING_INPUT = "waiting_input"
    CLEANING = "cleaning"
    BLOCKED = "blocked"

@dataclass(slots=True)
class ManagerActivity:
    phase: ManagerPhase
    current_task_id: str | None
    planned_workers: int
    task_phases: dict[str, dict[str, object]]
    active_session_record_id: str | None
    updated_at: str
```

Every manager phase transition persists before starting the corresponding external request or Git action and returns to `IDLE` only after cleanup/failure handling completes.

### Base Ref Configuration

Add optional `base_branch` to each `[[projects]]` entry. Normalize it to `refs/heads/<name>` and persist the resolved `base_ref` in planning/artifact records. If omitted, resolve the base checkout's symbolic branch once at startup. A detached base checkout without explicit `base_branch` fails `master doctor` and blocks worker dispatch rather than guessing from `HEAD`.

### Input Journal

Every typed, voice, and inbox input receives a stable ID before routing.

```python
class InputStatus(StrEnum):
    RECEIVED = "received"
    ROUTING = "routing"
    REPAIRING = "repairing"
    WAITING_RETRY = "waiting_retry"
    ROUTED = "routed"
    FAILED = "failed"

@dataclass(slots=True)
class InputRecord:
    id: str
    source: str
    text: str
    status: InputStatus
    attempts: int
    decision_receipt: dict[str, object] | None
    route_effects: tuple[dict[str, object], ...]
    answer_notification_id: str | None
    pending_input_id: str | None
    error_kind: str | None
    error: str | None
    retry_at: str | None
    created_at: str
    updated_at: str
```

Each route effect has a preallocated stable effect ID, route index, kind, status (`pending|applying|applied|uncertain`), and result reference. Preallocate the answer notification ID and all route effects before any side effect. The journal replaces split inbox-only routing receipts as the exactly-once authority.

Every destination is idempotent by effect ID: task IDs derive from input/effect ID, feedback and pending-answer records store it, repository actions use it as their action ID, and notifications use a preallocated notification ID. For manager messages, include the effect ID in the prompt and inspect the persistent manager session for that marker before retrying. If delivery cannot be proven after a crash, mark the effect `uncertain` and require manager/user review rather than sending it twice.

Persist `applying` before an effect and `applied` with its result afterward. Startup reconciles every `applying` effect from destination state. Answer publication is derived from the durable answer notification ID, not a write-after-publish boolean.

`ROUTED` and `FAILED` are terminal; `WAITING_RETRY` is nonterminal. Retry transient timeout/unavailability failures with capped exponential backoff for up to three attempts. Semantic repair remains limited to one correction turn inside one routing attempt. After the retry limit, mark `FAILED`, retain the input for diagnosis, and require explicit resubmission. Bound retained terminal records by the existing processed-input retention policy, but never prune a nonterminal record.

## 12. Repository Coordination and State Machines

Create `src/master/harness/repository.py` for canonical checkout identity, Git common-directory lock identity, read-only inspection, fingerprints, shared locks, and action coordination.

Use one in-process `asyncio.Lock` plus a process-level advisory lock per Git common directory. Actions spanning the root and registered submodules persist every participant lock ID and acquire leases in sorted canonical order. All Master-owned stash, restore, commit, worktree creation, rebase, integration, and cleanup operations use these leases. External Git commands cannot be forced to honor the lock, so every action still verifies preconditions immediately before mutation and results immediately afterward.

### Admission Guard

Run one guard after task persistence and again before planning and dispatch:

1. Resolve the project's checkout and lock identities and inspect recursive dirty state.
2. If clean, allow the queued task to continue.
3. If dirty, cancel or invalidate any in-flight plan for that task.
4. Attach its `TaskRef` to the matching unresolved repository gate, or create a new gate and typed pending input.
5. Exclude every attached task from `Backlog.eligible()` and background scheduling.
6. Publish one categorized required-input event and concise held status.

If a held repository becomes clean externally, release its gate, return attached tasks to normal eligibility, resolve the pending input, and emit one decision event. Editing the dirty work changes the fingerprint but does not create repeated prompts while the same gate remains held.

### Pending-Answer Flow

1. Handle explicit slash commands before the LLM.
2. Handle `/answer <pending-id> <response>` deterministically.
3. For ordinary text with one open choice prompt, allow direct deterministic resolution only when the entire normalized input matches a declared option key or alias such as `commit`, `stash`, `hold`, or `cancel`.
4. Free-text answers and natural-language variants always pass through the Master and require an exact model-selected `pending_id`, even when only one prompt is open.
5. With multiple compatible inputs, require the Master decision to name an exact `pending_id`; otherwise ask one clarification.
6. Revalidate the pending input and target immediately before claiming it.
7. Persist the claim, execute the action, then resolve or reopen it based on verified outcome.

Inbox replay tracks the answer publication and each action route independently so a process restart cannot publish an answer twice or repeat a successful repository mutation.

### Manager Commit Action

`ProjectManager.commit_repository_changes()` receives a repository action ID and a structured inventory of root/submodule status and diffs.

- Commit initialized registered submodules deepest-first, then update and commit parent repositories.
- Treat "squashed commits" as one or more coherent new commits from the pending working-tree changes; never rewrite existing history.
- Reject automatic commit or stash when an unregistered nested Git repository contains changes. Keep the gate open and require hold/cancel or explicit user cleanup; Git cannot safely capture ownership and contents of such repositories.
- Verify the repository is clean and `HEAD` advanced after the manager returns.
- If the manager response is lost after successful commits, reconciliation still completes the action from Git state.
- A partial commit that leaves dirty state keeps the gate blocked and reports exactly which repositories remain dirty.

### Stash and Restore

Before stashing, persist the participant inventory, pre-action stash refs, entry IDs, and unique messages of the form `master:<stash-set-id>:<entry-id>`. Stash initialized recursive submodules deepest-first, then the root repository. After each successful stash, resolve its full OID, create its durable ref, and persist both immediately. On restart, reconcile an interrupted push from the stash reflog and unique message before allowing another action. A partial failure records `PARTIAL`, keeps the gate closed, and never dispatches workers.

Release tasks only after every affected repository verifies clean.

Offer restoration when all stash-covered tasks are terminal and the repository has no active worker, waiting task, review, integration, cleanup, or other repository action. The base must also be clean.

Restore root-first, then descendants, using the exact full OID and preserving index state when possible. Verify all applications before dropping any owned stash entry or durable ref. A conflict records `CONFLICTED`, preserves every unresolved object, and requires a new explicit choice before a manager alters user work. `Keep stashed` records `KEPT` and suppresses further automatic prompts.

### Rebase, Integration, and Cleanup

Create worker branches from a resolved base SHA rather than implicit `HEAD`. Persist the artifact before launching its worker.

Before review:

1. Validate artifact ownership and inspect whether the worker worktree is clean and committed.
2. If uncommitted work exists and the worker session is live, resume it with an explicit commit request. Otherwise the project manager reviews and commits salvageable work inside the worker worktree. If neither can produce a clean committed branch, mark the artifact `RETAINED` with an actionable error and do not rebase.
3. Resolve the latest configured base ref under the repository lease.
4. If stale, journal a rebase action and rebase the worker branch onto the latest base.
5. Let the manager resolve mechanical conflicts in the worker worktree; escalate semantic choices.
6. Verify no rebase state remains, then update current base and head SHAs.
7. Review, integrate, and run final checks.
8. Verify the worker head is represented in the final base history before cleanup.

Use ancestry-preserving integration so branch cleanup and recovery can be verified. Cleanup is journaled and performed under the same repository lease: mark `CLEANING`, remove the worktree, delete only a verified merged branch, clear session branch/path fields, mark `CLEANED`, and remove terminal worker session records.

### Startup Recovery

For every nonterminal worker artifact:

- Validate the branch with Git refs.
- Validate worktree path, common directory, checked-out branch, and managed directory using `git worktree list --porcelain`.
- Never substitute the base repository for a missing worker worktree.
- If an unmerged branch exists without a worktree, create a temporary managed recovery worktree and mark it `RETAINED`.
- If the branch is already merged, resume cleanup.
- If neither branch nor valid worktree exists, mark it `LOST` unless integration was already verified.

Reconcile all nonterminal repository actions before scheduling tasks. Resume a `QUEUED` action only after its pending input is resolved/claimed and its preconditions still match; otherwise cancel the action record and reopen the input. Verify `RUNNING`, `WAITING_MANAGER`, and `INTERRUPTED` actions from session and Git state. Only genuine unmerged artifacts are sent to manager review.

If a nonterminal repository action names a manager session that survived process replacement, reconnect to that session and fence it before inspecting Git: wait for its active prompt to finish or abort it, then verify the action. Do not acquire a new action lease or schedule repository work while an unfenced action-owning session may still mutate the checkout.

Startup reconciliation also handles every other nonterminal state before normal input or scheduling loops begin:

- Reset `PendingInputStatus.RESOLVING` to `OPEN` unless its associated action verifies successful; then resolve it.
- Reconcile `STASHING`, `PARTIAL`, and `RESTORING` stash sets from owned refs, unique reflog messages, and worktree state.
- Reissue one restore prompt for an `AWAITING_RESTORE` set once its idle predicate is true.
- Preserve `KEPT` and `CONFLICTED` sets without automatic mutation.
- For `RestartStatus.RESTARTING`, determine whether this is the replacement process and clear it after successful startup; otherwise mark it failed and re-prompt.
- Recreate a visible prompt for `RestartStatus.FAILED` and continue coalescing later source changes.
- Resume nonterminal input records from their persisted retry state without repeating completed routes or answers.

### Cancellation State Machine

Allow `TaskState.QUEUED -> TaskState.CANCELLED`. `CANCELLED` is terminal and satisfies no dependency that requires `DONE`.

Cancelling a gated task removes its task reference from the gate, planning state, pending schedules, parallel authorization, active/waiting runtime maps, and pending feedback. It never deletes worker artifacts because cancellation is allowed only before planning/dispatch in this flow. If the cancelled task is current, advance to the oldest remaining task and append a revised prompt. If no task remains, resolve the pending input and release/remove the gate without mutating the dirty checkout.

## 13. Master Decision and Context Contract

### Structured Decision

Extend `OpenCodeClient.prompt()` to accept a JSON-schema format and extract the structured result from `response["info"]["structured"]`; inspect `response["info"]["error"]` on failure. Feature-detect the request/response contract and fail clearly if unsupported instead of relying only on the reported OpenCode version. The Master returns:

```json
{
  "schema_version": 1,
  "answer": "string or null",
  "routes": [
    {
      "kind": "task|feedback|pending_input_answer|project_message|meta|control|no_action",
      "project": "canonical project or null",
      "task_id": "task id or null",
      "pending_id": "pending input id or null",
      "title": "",
      "description": "",
      "acceptance_criteria": [],
      "message": "",
      "control": "quit|clear_tasks|voice_on|voice_off|voice_toggle|null"
    }
  ],
  "clarification": {
    "question": "string",
    "candidate_projects": [],
    "candidate_task_ids": [],
    "candidate_pending_ids": []
  },
  "confidence": 1.0
}
```

Validation rules:

- `answer` may coexist with action routes and is limited to 4,000 characters.
- Clarification is mutually exclusive with answer and routes.
- `pending_input_answer` requires a currently open exact pending ID.
- `project_message` is for project-domain reasoning; orchestration/status questions use the top-level answer.
- `no_action` is valid only for voice and must be the sole route.
- Natural-language destructive controls return a control route but never execute directly.
- Revalidate all project, task, pending, and control targets immediately before dispatch.
- Preserve current limits of 200 title characters, 4,000 description/message characters, 10 acceptance criteria, and bounded route count.

The request sent to OpenCode is one JSON object containing stable input ID/source/text, the authoritative status snapshot, and compatible pending candidates.

A natural-language control route creates a typed `CONTROL_CONFIRMATION` pending input naming the exact slash command and offering `confirm` or `cancel`; it does not execute the command. Confirming invokes the same Python handler as the explicit slash command. Explicit slash commands continue to bypass the LLM and execute immediately according to their existing safety rules.

### Tool Policy

Replace `autonomous_environment(allow_tools: bool)` with an explicit permission policy. The Master policy denies everything first, then allows read/search tools for configured project roots and the data directory while denying secret patterns. Managers and workers retain their existing autonomous policy.

Persist a policy and prompt version in the session record. Recycle a restored Master session when either version is stale, because permissions belong to the existing OpenCode server process.

### Failure and Fallback

On timeout, malformed structured output, failed validation, or OpenCode failure:

- Perform no queue mutation, manager forwarding, pending-input resolution, or control action.
- Do not invoke the current mutating keyword fallback router.
- Preserve inbox items and pending inputs for retry.
- Emit one concise, actionable error for typed input.
- Ignore only confidently ambient voice input.

Validate the whole decision before applying any route. Persist an inbox decision receipt, then track answer publication and each route independently for exactly-once replay.

### Routing Error Recovery and Visibility

Do not collapse every `RoutingError` into `I couldn't confidently interpret that request`. Classify failures so Master can distinguish user ambiguity from defective model output and stale runtime state.

```python
class RoutingErrorKind(StrEnum):
    LOW_CONFIDENCE = "low_confidence"
    INVALID_OUTPUT = "invalid_output"
    UNKNOWN_PROJECT = "unknown_project"
    STALE_TARGET = "stale_target"
    AMBIGUOUS_INPUT = "ambiguous_input"
    ROUTER_UNAVAILABLE = "router_unavailable"
```

`RoutingError` carries:

```text
kind                 stable machine-readable category
diagnostic           exact parser/validation error for internal events
user_message         safe actionable explanation, when known
confidence           optional model confidence
repairable           whether one semantic repair attempt is allowed
```

Handle errors as follows:

1. OpenCode JSON-schema retries handle syntactic shape/type failures first.
2. Python performs semantic validation against the current authoritative snapshot.
3. For a repairable semantic failure, send one correction turn to the same Master session containing the exact validation error and valid candidate IDs/names. Request a complete replacement decision, not a partial patch.
4. Rebuild or revalidate the live snapshot before applying the repaired decision.
5. If repair fails, publish a targeted clarification or availability message and perform no action.

Repairable model-output defects include missing task fields, missing answer text, unsupported enum values, and a project/task/pending target that can be corrected from an unambiguous candidate list. Do not make the user rephrase valid input because the model omitted a required JSON field.

User ambiguity is not a model-output defect:

- If the model returns a concrete clarification, publish it even when confidence is below the normal action threshold.
- Low-confidence decisions without a clarification receive one repair turn asking the LLM to formulate a specific question.
- If exactly one configured project or pending target is valid, Python may canonicalize it; otherwise the LLM must name a candidate or ask.
- Stale feedback/task targets produce a current-state clarification rather than silently succeeding or falling back to keyword routing.

Normal stream messages remain concise and actionable, for example:

- `Which project should receive this task: master or podium?`
- `That task is no longer active. Should this be a new task?`
- `Master could not produce a valid task description after retrying. No task was created.`
- `Master routing is temporarily unavailable. Your input was retained for retry.`

Publish the exact validation reason as an `internal_diagnostic` event with input ID, error kind, repair attempt, and sanitized model-output metadata. It is visible through `master monitor --internal`, not the default stream. Never include secrets or full user/repository content in diagnostic metadata.

Do not relax safety invariants merely to accept malformed output. Task routes still require a canonical project and implementation-ready task content; pending answers still require live targets; destructive controls still require explicit Python handling. Structured output and repair make the model satisfy those invariants instead of shifting failures onto the user.

### Native Compaction

Configure OpenCode automatic compaction and pruning for the Master process. Retain a recent verbatim tail and anchored summaries; use the current status snapshot as truth after every compaction. Remove `_route_count` entirely. Do not use cumulative `SessionRecord.token_count` as context-window usage.

If native compaction fails or the context overflows, replace the Master session and seed it from the current snapshot, recent significant events, and the latest available compaction summary.

## 14. Status Service Contract

Create `src/master/core/status.py`. It reads `MasterConfig`, `RuntimeState`, `BacklogStore`, categorized event history, the clock, and the read-only `RepositoryInspector`. In-process status commands, Master context, and external monitoring all consume the same schema. Repository inspection must never acquire a mutation lease or alter Git state.

### Snapshot Shape

```json
{
  "schema_version": 1,
  "generated_at": "RFC3339 UTC",
  "runtime_version": 8,
  "last_project": "master",
  "voice": {"enabled": false, "draft_status": null},
  "projects": [],
  "pending_inputs": [],
  "repository_gates": [],
  "recent_events": [],
  "truncation": {}
}
```

Each project contains canonical name, aliases, path, repository branch/HEAD/dirty state, manager session and activity, task counts and bounded task rows, and bounded live/recoverable worker rows.

Worker rows include ID, task, assignment, session status, branch, worktree, base revision, worker revision, latest-turn context usage, last activity, stale flag, and session tail.

Bounds for Master context:

- 20 rows per nonterminal task group
- 10 recent completed and 10 failed/cancelled tasks per project
- 20 live or recoverable workers per project
- Last 6 non-empty worker-tail lines, at most 1,000 characters
- 20 pending inputs
- 30 significant events, at most 500 characters each

Every bound reports omitted counts in `truncation`; truncation is never silent.

Persist manager activity whenever phases change so the same service works outside the live process. `/status` accepts project aliases and returns concise failures for unknown or ambiguous targets without invoking the LLM.

## 15. Monitor Protocol

Implement `src/master/monitor.py` without constructing `MasterApplication` or attaching to OpenCode. It must never initialize, rename, quarantine, or write a state file. Add a non-mutating `StateStore.load_read_only()`.

### Output

`--json` always emits compact versioned NDJSON. With `--no-follow`, emit exactly one line and exit 0:

```json
{"schema_version":1,"type":"snapshot","data":{}}
```

Follow mode emits categorized events and material runtime deltas:

```json
{"schema_version":1,"type":"event","event":{}}
{"schema_version":1,"type":"progress","observed_at":"...","project":"master","task_id":"...","worker_id":"...","changes":{}}
```

Human mode prints a compact snapshot followed by timestamped project/category messages. Project and task filters apply to snapshot, events, and progress. `--internal` adds internal diagnostics and sensitive session detail; routine lifecycle events remain included in monitor output without it.

### Following Files

- Capture notification-file inode and byte offset before loading the initial snapshot.
- Read only complete newline-terminated JSON records.
- Detect truncation or inode replacement and reopen.
- Deduplicate by notification ID across restart/reopen.
- Poll atomic `runtime.json` replacements and emit meaningful task/manager/worker deltas.
- Keep JSON stdout machine-readable; send diagnostics to stderr.
- Missing runtime state produces an empty/stale snapshot and continues in follow mode.
- Corrupt runtime state exits 1 without moving or rewriting it.
- Missing notification files are polled until created.
- Malformed complete JSONL rows are reported and skipped.
- Ctrl-C exits 130; broken pipe exits 0.

## 16. Notification Schema and Visibility

Add `NotificationCategory` with these serialized values:

```text
user_input, master_answer, required_input, decision,
task_lifecycle, completion, failure, worker_progress,
repository_state, recovery, system_lifecycle, internal_diagnostic
```

Notification schema version 2 adds `category`, authoritative `task_id`, authoritative `worker_id`, `pending_id`, `pending_revision`, `supersedes_notification_id`, and JSON-serializable `data`. Keep existing fields and positional constructor compatibility. Production call sites supply category explicitly. Append-only updates always receive a new notification ID; monitor deduplication remains notification-ID based.

Legacy records without a category are classified once during loading using existing patterns, levels, input source, and context. Unknown future categories load as `internal_diagnostic`. Do not rewrite old JSONL records.

Default visibility:

| Category | Main stream | Tasks enabled | Monitor |
|---|---:|---:|---:|
| User input, Master answer, required input, decision | Yes | Yes | Yes |
| Completion or any non-internal error | Yes | Yes | Yes |
| Task lifecycle, worker progress | No | Yes | Yes |
| Repository, recovery, system lifecycle | No | No | Yes |
| Internal diagnostic | No | No | `--internal` |

Repository blockers become `required_input`, `decision`, or `failure`; routine repository mechanics remain hidden.

`internal_diagnostic` is always hidden from the main stream even when its level is error; the same failure must have a separate sanitized `failure` or `required_input` event when user action or awareness is needed. This prevents raw router/session diagnostics from leaking into normal output.

## 17. Restart State Machine

Persist one coalesced request:

```python
class RestartStatus(StrEnum):
    AWAITING_DECISION = "awaiting_decision"
    WAITING_FOR_IDLE = "waiting_for_idle"
    RESTARTING = "restarting"
    CANCELLED = "cancelled"
    FAILED = "failed"

@dataclass(slots=True)
class RestartRequest:
    id: str
    status: RestartStatus
    changed_paths: tuple[str, ...]
    pending_input_id: str | None
    generation_nonce: str | None
    requested_at: str
    updated_at: str
    error: str | None
```

`SourceWatcher` reports sorted relative paths and never calls `execv`. It updates its baseline before invoking the callback and tolerates files disappearing during a scan.

Active work means any in-flight Master, manager, planner, or worker OpenCode request; a worker tied to a nonterminal task; manager review/integration; or an active repository action/lease. Source changes during any of these states require the restart prompt. Repository mutation checkpoints govern when an accepted restart may execute.

- Idle: persist state and restart automatically.
- Restart now: wait only for the current uninterruptible repository action to reach a checkpoint, then restart.
- Restart when idle: persist intent and restart when the active-work predicate becomes false.
- Cancel: clear the request and treat current changed paths as observed; only later changes create another request.

Further changes union into the existing request and update one prompt. Before replacement, generate a nonce, persist it with `RESTARTING`, and pass it to the replacement process through `MASTER_RESTART_NONCE`. The replacement clears the request only when its environment nonce matches persisted state. A later manual start with no matching nonce treats `RESTARTING` as a failed/interrupted replacement and recreates the prompt. Move controlled `execv` outside `SourceWatcher` and after event-loop/terminal cleanup while deliberately leaving OpenCode servers available for reconnection. An `execv` failure records `FAILED`, publishes a visible error, and recreates a recoverable prompt.

## 18. Adaptive Composer Contract

Implement `AdaptiveComposer(TextArea)` in `ui/tui.py` with a custom `Submitted` message because Textual `TextArea` has no submit event.

- Plain Enter prevents TextArea's default newline and posts `Submitted(text)`.
- Shift+Enter replaces the current selection with `\n`.
- Other keys use normal TextArea processing.
- Use `soft_wrap=True`, compact presentation, no line numbers, and no cursor-line highlighting.
- CSS uses automatic height with minimum one visual input line and maximum 10 terminal rows, then vertical scrolling.
- Strip only outer whitespace on submission; preserve internal newlines and pasted multiline content.

Update all `Input` assumptions: `.value` to `.text`, submitted/changed event types, flat cursor positions to `(row, column)`, selection checks, focus/type queries, quit handling, and voice draft synchronization.

Voice behavior remains unchanged: transcripts appear in the composer, edits persist to the draft, Enter submits, Shift+Enter edits, Escape cancels and collapses, and `vv` toggles only as the final two characters when no voice draft is active.

## 19. Migration and Compatibility

Runtime version-7 migration must preserve existing tasks, pending questions, sessions, and presentation state.

- Merge legacy `routing_receipts`, `completed_route_actions`, and `processed_inputs` into `InputRecord` entries. A receipt retains its decision; completed route indexes become applied route-effect records with deterministic legacy IDs. A processed input with no receipt becomes a terminal tombstone and must not replay.
- Convert legacy `pending_route` into a route-clarification `PendingInput` carrying its original request, question, source, and expiry. Preserve `ambiguous_inputs` as clarification context rather than new actions.
- Convert legacy task questions into typed pending records when valid project/task context identifies the target; their prompt itself is sufficient. Convert route clarifications only when the original request is recoverable. Preserve other unknown legacy prompts in history, emit one sanitized failure explaining that the question must be asked again, and do not create an actionable pending record without enough target/request context.
- Infer legacy worker artifacts only after validating their branch/worktree. Use merge-base for base SHA when reliable; otherwise mark retained for review.
- Purge stopped worker records whose branch and worktree no longer exist.
- Discover historical `master auto-stash before ...` entries as orphaned recovery candidates, but never auto-apply them because ownership is not reliable.
- Invalidate ready plans when base SHA is absent, changed, or the repository is dirty.
- Continue loading old backlog task states; newly saved backlogs support `cancelled`.
- Continue loading notification schema 1 without rewriting durable history.
- Recycle restored Master sessions with stale prompt/tool-policy versions.

Migration is idempotent: loading and saving the migrated state twice produces the same version-8 representation.

## 20. File-Level Change Map

| File | Responsibility |
|---|---|
| `src/master/core/models.py` | New enums/models, notification v2, runtime v8 serialization |
| `src/master/core/state.py` | Idempotent migration and non-mutating read-only load |
| `src/master/core/status.py` | New shared status snapshot/selectors |
| `src/master/core/loop.py` | Admission guards, typed answers, status/stream commands, restart coordination |
| `src/master/core/queue.py` | Categorized events and presentation-only stream clearing |
| `src/master/core/restart.py` | Path-aware watcher with no direct process replacement |
| `src/master/tracking/tasks.py` | `CANCELLED` state and transitions |
| `src/master/tracking/backlog.py` | Cancelled persistence and gate-aware eligibility input |
| `src/master/harness/repository.py` | New identity, inspection, locks, fingerprints, action coordinator |
| `src/master/harness/worktree.py` | Full stash OIDs/restore, explicit base SHA, rebase, ownership validation |
| `src/master/harness/manager.py` | Commit action, persisted activity, freshness/review/integration flow |
| `src/master/harness/router.py` | Structured decisions, answers, pending targeting, no route-count reset |
| `src/master/harness/acp.py` | Structured output and native compaction API/config support |
| `src/master/harness/session.py` | Explicit tool policies, policy versions, artifact linkage and pruning |
| `src/master/ui/stream.py` | Category visibility rather than message regexes |
| `src/master/ui/tui.py` | Adaptive composer and stream preference wiring |
| `src/master/monitor.py` | New read-only snapshot/follow CLI implementation |
| `src/master/config.py` | Task-update default, OpenCode feature/version settings, optional base ref |
| `src/master/__main__.py` | `monitor` parser and dispatch |
| `data/plans/architecture.md` | Correct current and target architecture |
| `README.md` | New commands, input keys, dirty flow, and monitoring examples |

## Implementation Order

Deliver in dependency-ordered, independently testable phases:

1. **State and events:** runtime-v8 models/migration, typed pending inputs, notification v2, manager activity, presentation-only stream clearing.
2. **Repository safety:** repository coordinator, admission guards, one gate per repository, direct pending answers, commit/stash/hold/cancel actions.
3. **Git durability:** owned stash restoration, explicit worker artifacts/base SHAs, rebase/integration verification, recovery and cleanup reconciliation.
4. **Master intelligence:** explicit tool policy, structured decision schema, enriched status context, non-mutating failure behavior, native compaction.
5. **Observability:** shared status service, `/status`, `master monitor`, stream task-update configuration and runtime controls.
6. **Lifecycle UX:** coalesced restart decisions and adaptive TextArea composer.
7. **Documentation:** correct architecture, README commands/flows, migration and configuration notes.

Do not land the repository gate without its persisted action journal and restart reconciliation; otherwise a process restart can repeat a partially completed Git mutation. Do not land `master monitor` before notification categories and read-only state loading exist.

## Feature-Level Verification

Add focused regression coverage alongside each phase.

### State, Migration, and Events

- Runtime-v7 to v8 migration is idempotent and preserves sessions, tasks, planning, pending questions, voice, and stream position.
- Notification v2 round-trips all fields; legacy notifications receive the expected inferred category without rewriting JSONL.
- Revised pending prompts append new notification IDs with stable pending ID, revision, and supersession metadata.
- Unknown categories and malformed complete JSONL records degrade safely.
- `/clear-stream` changes replay visibility without deleting durable events or pending inputs.
- A restored Master session with stale prompt/tool-policy version is replaced.

### Repository Gate and Pending Inputs

- A dirty task is persisted and shown as held before any schedule or planner request.
- Dirt appearing between admission, planning, and dispatch creates a gate and invalidates stale planning.
- Multiple tasks/projects sharing the same base checkout create one gate and one pending input; separate linked worktrees have separate gates but share a mutation lock.
- Plain direct answers, natural-language answers, ambiguous answers, and `/answer` target the correct pending input.
- A pending input remains open after action failure and resolves only after verified success.
- Plain cancel advances the gate's current task; targeted cancel preserves other tasks and audit history.
- External cleanup releases a held gate once without repeated prompts.
- Inbox replay does not repeat a successful action or duplicate a Master answer.

### Commit, Stash, and Restore

- Manager commit action creates logical commits, verifies clean state, and releases the gate.
- Manager timeout after a successful commit is reconciled from Git state.
- Partial commits and unregistered nested repositories leave the gate blocked with a useful error.
- Full stash OIDs and durable refs persist after each repository is stashed.
- Recursive stash partial failure survives restart and never dispatches work.
- A crash between `git stash push` and durable-ref persistence is reconciled from the unique reflog marker.
- Multi-repository actions acquire participant locks in canonical order without deadlock.
- Restore is blocked by active workers, waiting tasks, review, integration, cleanup, dirty base, or another repository action.
- Restore success verifies before dropping owned refs; keep-stashed suppresses re-prompting.
- Restore conflict preserves objects and requires another explicit decision.

### Worker Freshness and Recovery

- Worker artifacts persist base ref/SHA and branch from that exact SHA.
- Base advancement triggers rebase before review and updates artifact revisions.
- Rebase conflict is journaled, resolved in the worker worktree, and never exposes a conflicted base checkout.
- Missing branch, missing worktree, wrong repository ownership, merged branch, and genuine retained branch follow distinct recovery paths.
- A branch without a worktree receives a managed recovery worktree rather than using the base directory.
- Cleanup clears artifact/session branch fields, deletes only verified merged branches, and resumes idempotently after restart.
- A surviving action-owning manager session is fenced before startup reconciliation mutates or inspects its checkout.
- Dirty uncommitted worker work is resumed/committed before rebase or retained without touching the base checkout.

### Master Router and Context

- Structured output extraction and schema validation reject malformed or stale targets.
- OpenCode structured-output capability detection accepts the supported `info.structured` response and reports `info.error` failures.
- One decision can publish an answer and create a task exactly once.
- Orchestration questions are answered by Master; project-domain messages reach the project manager.
- Pending-input answers require an open exact pending ID when several inputs exist.
- Repairable semantic failures receive one correction turn and never create partial effects.
- Low-confidence clarifications are shown instead of being replaced by a generic rephrase message.
- Router failure performs no mutation and preserves inbox/pending work.
- Targeted user errors remain concise while exact sanitized diagnostics appear only in `master monitor --internal`.
- Master read/search permissions work across configured roots while mutation, shell, network, and secret reads remain denied.
- More than 100 inputs reuse the same healthy Master session.
- Native compaction configuration is passed to OpenCode and current snapshots remain authoritative afterward.
- Snapshot bounds, ordering, tails, revisions, gates, events, and omitted counts are deterministic.

### Status, Monitor, and Stream

- Every `/status` selector matches the shared status service and handles aliases/unknown targets deterministically.
- Monitor snapshot-only human and NDJSON output satisfy their contracts.
- Follow handles partial lines, malformed records, truncation, inode replacement, Master restart, and notification deduplication.
- Runtime polling emits only material manager/worker/task progress changes.
- Project/task/internal filters apply consistently to snapshots, events, and progress.
- Monitor never writes, initializes, or quarantines runtime files, including on corruption.
- Stream visibility matches the category matrix; user-facing failures remain visible while raw internal diagnostics require `--internal`.
- Config default and persisted runtime task-update override survive restart.

### Restart and Composer

- SourceWatcher reports sorted added, removed, and modified paths and coalesces subsequent changes.
- Idle source changes restart automatically; active work creates one persisted pending input.
- Restart now waits for a repository checkpoint; restart-when-idle and cancel survive restart.
- Failed process replacement creates a visible recoverable prompt.
- Composer initial height, soft wrapping, explicit-line growth, and 10-row cap behave correctly.
- Enter submits without inserting a newline; Shift+Enter inserts one at the current selection.
- Multiline text reaches typed and voice submission with internal newlines unchanged.
- Submit, clear, and voice cancel restore minimum height; `vv` and selected-text copy behavior remain intact.

Run `pytest` and `ruff check .` after every phase and for final verification. A broader deterministic process-level end-to-end harness remains a separate project.

## Resolved Design Decisions

- Dirty tasks are queued first, then gated before planning; no automatic stash or commit occurs.
- One repository-level prompt covers all tasks sharing the same dirty state.
- Commit is a direct manager maintenance action, not a worker task and not a generated WIP commit.
- "Squashed commits" means coherent new commits from pending changes, never rewriting existing history.
- Held tasks remain queued and derive held status from the gate; cancelled tasks remain in backlog history.
- Stash restoration is prompted only after all covered work and repository mutation are idle.
- Existing workers rebase onto the latest base before integration.
- The existing Master OpenCode session gains tools and direct-answer capability; no second assistant session is added.
- Master uses bounded current state plus on-demand read/search tools, not the entire raw stream in every prompt.
- Master context uses native rolling compaction rather than a 100-route reset.
- Router validation remains strict, but repairable model-output failures receive one automatic correction turn and actionable diagnostics.
- Keyword fallback never mutates orchestration state after an LLM routing failure.
- Main stream remains concise; status, monitor, queue pane, and attachment expose detail.
- `master monitor` means snapshot plus follow and is strictly read-only.
- Task lifecycle updates default off but have config and runtime controls.
- Active-work source changes ask before restart; idle changes restart automatically.
- Pending inputs are answered directly, with `/answer` as a deterministic fallback.
- Composer starts as one line, wraps/grows, submits with Enter, and inserts a newline with Shift+Enter.
- Test-suite architecture and new broad end-to-end infrastructure are out of scope for this plan.

## Completion Criteria

This work is complete when:

- Master never silently stashes or commits dirty user work
- No task begins planning or worker execution while its repository gate is unresolved
- Explicitly stashed work has a durable, safe restoration path
- Worker integration accounts for base-branch changes
- The existing Master OpenCode session has tools, richer context, rolling memory, and direct-answer capability
- Normal stream output is concise while detailed state remains available on demand
- External monitoring provides both a current snapshot and live follow mode
- Source-change restarts do not surprise users during active work
- Main input supports wrapped, growing multiline composition with the agreed key behavior
