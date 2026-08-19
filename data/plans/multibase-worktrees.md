# Multibase Worktrees

Route tasks to long-lived worktree branches instead of always merging into the main checkout.
Separate research tasks from code tasks with a distinct execution path.

## Core Concepts

- **target_ref**: optional branch name on a Task (e.g. `v3`, `rnd`). When set, workers branch off that ref and merge back into it. When unset, current behavior (main checkout HEAD).
- **TaskKind.RESEARCH**: replaces INVESTIGATION. Covers investigation, brainstorming, and research. No worktree, no merge — output is a spec/brief/answer.
- **TaskStatus.WAITING**: real status for tasks blocked on user input. Planner pauses. Displayed pink/magenta.
- **/merge command**: user-initiated rebase + ff-merge of one worktree branch into another.

## Data Model

### Task entity (`core/entities.py`)

Add `target_ref: str | None` field. Default `None`.

### DB schema (`db/schema.py`)

Add `target_ref TEXT` column to `tasks` table. Migration adds column with `ALTER TABLE`.

### Enums (`core/enums.py`)

- Rename `TaskKind.INVESTIGATION` → `TaskKind.RESEARCH`
- Add `TaskStatus.WAITING` between RUNNING and REVIEWING
- Valid transitions: `{PLANNING, RUNNING, REVIEWING} → WAITING`, `WAITING → {PLANNING, RUNNING, REVIEWING}` (returns to previous status)

## Router Changes (`roles/master.py`)

Extend the LLM classification prompt:
- Include active worktree branches per project in the context
- Add `target_ref` to the task JSON schema: `{"action": "task", "project": "...", "kind": "...", "target_ref": "...", "summary": "..."}`
- Add kind definitions so the LLM reliably distinguishes research from code tasks:
  - `feature`: build something new
  - `bug`: fix broken behavior
  - `research`: explore, investigate, brainstorm — output is findings, not code
  - `chore`: maintenance, cleanup, refactoring

### Branch discovery

New method on WorktreeManager: `discover_branches(project_path: Path) -> list[str]`
- Parses `git worktree list --porcelain`
- Returns branch names for worktrees that are siblings of `project_path`
- Called by router to populate the prompt context

## Planner Changes (`roles/planner.py`)

### Code tasks (feature/bug/chore)

When `task.target_ref` is set:
1. Resolve target_ref → worktree path via `WorktreeManager.resolve_worktree(branch)`
2. Use that branch as `base_ref` in `WorktreeManager.create()`
3. Rebase onto `target_ref` (not detected parent)
4. FF-merge into the target worktree (not main checkout)

When `target_ref` is None: unchanged behavior.

### Research tasks

Different execution path:
1. QUEUED → PLANNING: planner decomposes into research questions (no worker briefs)
2. PLANNING → RUNNING: single researcher session (no worktree, no git operations)
3. RUNNING → REVIEWING: manager reviews findings
4. Skip INTEGRATING entirely
5. REVIEWING → DONE: output saved (streamed to TUI, optionally persisted to `data/plans/`)

### WAITING status

When a task needs user input (inbox question / worker escalation):
1. Store previous status
2. Transition to WAITING
3. Planner pauses (awaits inbox response)
4. On answer: transition back to stored previous status

## WorktreeManager Changes (`worktree/manager.py`)

### New methods

```python
async def resolve_worktree(self, branch: str) -> Path | None
```
Parses `git worktree list --porcelain`, returns worktree path for the given branch. Returns `None` if no worktree exists.

```python
async def discover_branches(self, project_path: Path) -> list[str]
```
Returns branch names for all worktrees that are siblings of `project_path` (same git dir).

## TUI Changes

### Task queue — adaptive nested tree

When tasks target multiple branches:
```
▸ master
    main
      ☐ fix the bug           (yellow — running)
      ✓ add feature            (green — done)
    v3
      ☐ implement X            (cyan — planning)
▸ podium
    ☐ update docs              (dim — queued)
```

When all tasks target one branch (or none have target_ref): skip branch level, current flat display.

### Status colors

```python
_TASK_STATUS_STYLES = {
    "queued":      "dim",
    "planning":    "cyan",
    "running":     "yellow",
    "reviewing":   "orange3",       # was yellow
    "waiting":     "magenta",       # NEW — pink
    "integrating": "bold cyan",
    "done":        "green",
    "failed":      "grey50",
    "cancelled":   "red",
}
```

### Kind color override

Research tasks display in purple regardless of status (kind overrides status color).

### /merge command

```
/merge <source_branch> <target_branch>
```

Example: `/merge v3 main`

1. Resolve both branches to worktree paths
2. Confirm: "Rebase v3 onto main and ff-merge?"
3. In v3 worktree: `git rebase main`
4. In main checkout: `git merge --ff-only v3`
5. Show result in stream (success / conflict)

## Files Changed

| File | Change |
|------|--------|
| `src/master/core/entities.py` | Add `target_ref` to Task |
| `src/master/core/enums.py` | Rename INVESTIGATION→RESEARCH, add WAITING, update transitions |
| `src/master/db/schema.py` | Migration: add `target_ref` column |
| `src/master/roles/master.py` | Router prompt: kind definitions, target_ref, branch context |
| `src/master/roles/planner.py` | Branch off target_ref, research execution path, WAITING status |
| `src/master/worktree/manager.py` | `resolve_worktree()`, `discover_branches()` |
| `src/master/app.py` | Adaptive tree display, status colors, kind color override, /merge command |
| `src/master/ui/renderer.py` | Stream event colors for new statuses |
