# /add command and control commands

## Commands

### /add

Two modes, distinguished by whether the argument looks like a path:

```
/add ~/work/podium              → add project "podium", detect default branch
/add ~/work/podium:develop      → add project, force "develop" as default
/add podium:feature-v2          → add branch "feature-v2" to existing project "podium"
```

**Add project flow:**
1. Expand `~`, resolve to absolute path
2. Validate: exists, is a git repo, basename doesn't collide with existing project
3. Detect default branch (main/master) unless `:branch` forces one
4. Create symlink: `<master_root>/projects/<name>/main` → resolved path
5. Append `ProjectConfig` to live config
6. Persist new `[[projects]]` entry to `master.toml`
7. Emit confirmation event to stream

**Add branch flow:**
1. Parse `<project>:<branch>` — project must already exist
2. Validate branch exists in the project's git repo
3. Add to project's `branches` list, set as `default_branch`
4. Persist to `master.toml`
5. Emit confirmation event to stream

### /cancel

Cancel a task. Always asks for confirmation before acting.

```
/cancel                        → cancel the most recently added task
/cancel fix-login              → fuzzy match on title
/cancel 3                      → 3rd task in queue
/cancel fix-login-abc123       → exact ID match
```

**Flow:**
1. No argument → select the most recently created active task
2. With argument → match by exact ID, queue position, or fuzzy title
3. If ambiguous (multiple matches), emit clarification listing candidates
4. Confirmation via inbox: create a `CONTROL_CONFIRMATION` inbox card
   - Card shows: `Cancel "Fix login validation"? [Yes] [No]`
   - Uses existing `InboxManager.create_card()` with `source_type="control"`
   - `_handle_command` spawns a background task that calls `wait_for_answer()`
   - On "Yes": set status to `cancelled`, cancel running agent, cleanup worktree
   - On "No": emit "cancelled" to stream, no action

### /revert

Revert changes committed by a completed task. Always asks for confirmation before acting.

```
/revert                        → revert the most recently merged task
/revert fix-login              → fuzzy match on title
```

**Flow:**
1. No argument → select the most recently completed (`done`) task
2. With argument → match by exact ID or fuzzy title (only `done` tasks)
3. If ambiguous, emit clarification listing candidates
4. Confirmation via inbox (same mechanism as /cancel):
   - Card shows: `Revert "Fix login validation"? [Yes] [No]`
   - On "Yes": find merge commit(s) for `m/<task_id>/*`, `git revert`, emit confirmation
   - On "No": no action

If the task hasn't been merged yet, cancel + cleanup the worktree instead.

## Confirmation mechanism

Both `/cancel` and `/revert` use the existing inbox system for confirmation.
`PendingInputKind.CONTROL_CONFIRMATION` already exists (unused) — this is its purpose.

```python
# In _handle_command, after resolving the target task:
card_id = await self._inbox.create_card(
    task_id=target_task.id,
    questions=[Question(text=f'Cancel "{target_task.summary}"?', options=["Yes", "No"])],
    source_type="control",
)
asyncio.create_task(self._await_confirmation(card_id, action=...))
```

The confirmation card appears in the TUI's inbox panel alongside task questions.
The user answers it the same way they answer any other inbox card.

## Config changes

### ProjectConfig

Add fields:

```python
@dataclass(frozen=True, slots=True)
class ProjectConfig:
    name: str
    path: Path
    aliases: tuple[str, ...] = ()
    max_workers: int = 4
    bootstrap: str | None = None          # shell command run in new worktrees
    branches: tuple[str, ...] = ()        # known branches
    default_branch: str | None = None     # current default (last-used or explicit)
```

Remove `base_branch` — replaced by `default_branch` + per-task branch selection.

### MasterConfig

Add mutation + persistence:

```python
def add_project(self, project: ProjectConfig) -> "MasterConfig":
    """Return new config with project added."""
    return replace(self, projects=self.projects + (project,))

def add_branch(self, project_name: str, branch: str) -> "MasterConfig":
    """Return new config with branch added to project."""
    ...

def save(self, path: Path) -> None:
    """Write current config to TOML file."""
    ...
```

Config stays frozen — mutation returns a new instance. `app.py` rebinds `self._config`.

### master.toml

```toml
[[projects]]
name = "podium"
path = "/Users/ab/work/podium"
bootstrap = "python -m venv .venv && .venv/bin/pip install -r requirements.txt && cd webapp && npm install"
branches = ["main", "develop"]
default_branch = "main"
```

## Worktree layout

All agent task worktrees go under master's tree:

```
~/work/master/projects/<project>/
  main -> ~/work/podium              ← symlink to actual checkout
  fix-bug-abc123/                    ← task worktree
  explore-feature-def456/            ← task worktree
```

### WorktreeManager changes

```python
def worktree_path(self, project_name: str, task_id: str) -> Path:
    return self._master_root / "projects" / project_name / task_id
```

`create()` gains a `bootstrap` parameter:

```python
async def create(self, project_path, project_name, task_id, base_ref="HEAD", bootstrap=None):
    wt_path = self.worktree_path(project_name, task_id)
    branch = self.branch_name(task_id, 0)
    async with self._lock:
        await run_git("worktree", "add", "-b", branch, str(wt_path), base_ref, cwd=project_path)
    if bootstrap:
        await run_shell(bootstrap, cwd=wt_path)
    return wt_path
```

## Branch selection in routing

### Router prompt update

Add branch context to the classification prompt:

```
Projects:
  master (branches: main; default: main)
  podium (branches: main, develop, v2-redesign; default: develop)
  podium last task branch: develop
```

### Inference priority

1. **Task context** — if the user mentions a branch or the task clearly maps to one
2. **Last-used branch** — the branch used in the most recent task for that project
3. **Project default_branch** — from config

The router LLM already returns `target_ref` per task. The prompt update gives it the
branch list and last-used info so it can make better choices.

### After routing, update default

When a task is created with a `target_ref`, update the project's `default_branch` to
that value. This makes "last-used" the new default for ambiguous inputs.

## Stream message on task creation

Currently `TASK_CREATED` exists but is in `_HIDDEN`. Change the renderer to show it:

```
podium:develop → Fix login validation
```

Format: `<project>:<branch> → <summary>`. Emit `TASK_CREATED` event from `_handle_input`
after inserting the task into the DB.

## Files touched

| File | Change |
|------|--------|
| `src/master/app.py` | `/add`, `/cancel`, `/revert` in `_handle_command()`; emit `TASK_CREATED` |
| `src/master/config.py` | `bootstrap`, `branches`, `default_branch` on ProjectConfig; `add_project()`, `add_branch()`, `save()` on MasterConfig; remove `base_branch` |
| `src/master/worktree/manager.py` | Master-rooted `worktree_path()`; `bootstrap` in `create()` |
| `src/master/roles/master.py` | Branch list + last-used in router prompt |
| `src/master/ui/renderer.py` | Remove `TASK_CREATED` from `_HIDDEN`; format as `project:branch → summary` |
| `src/master/core/enums.py` | Add `CANCEL` and `REVERT` to RouteAction if needed |
| `master.toml` | New fields on existing projects |

## Testing

- Path parsing: expand `~`, detect git repo, handle collisions
- Config mutation: add_project returns new config, save round-trips through TOML
- Branch add: validates branch exists, updates default
- Worktree path: master-rooted layout
- Bootstrap execution: runs in worktree cwd, failure handling
- Cancel: partial ID match, queue position, fuzzy title, ambiguous case
- Revert: find merge commits, handle unmerged tasks
- Router prompt: includes branches and last-used
- Stream format: `project:branch → summary`
