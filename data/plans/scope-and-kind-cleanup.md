# Scope & Kind Cleanup

**Goal:** Remove TaskKind as a behavioral enum. Router sets scope directly. Planner asks user before expanding scope. Rename execute → implement.

## Design Decisions

1. **Router returns scope directly** — `{"action": "task", "scope": ["explore"], "summary": "..."}`. No kind, no depth mapping.
2. **TaskKind removed** — no code branches on it. Summary describes the task.
3. **Scope is mutable** — stored in DB, planner expands it after user approval.
4. **Planner asks at scope boundary** — when current scope is exhausted, present options via AskUserQuestion. If next phase is in scope, continue automatically.
5. **No phase rollback** — feedback goes to the agent as a message within the current phase. Agent adapts naturally.
6. **execute → implement** — all phases: explore, design, plan, implement, review.
7. **Modify existing task** — scope expansion happens on the same task, preserving context.
8. **No suggested_next extraction** — the phase result text IS the context. User reads it and decides.

## Scope values the router can set

- `["explore"]` — just investigate
- `["explore", "design"]` — investigate and design
- `["plan", "implement", "review"]` — standard fix
- `["explore", "design", "plan", "implement", "review"]` — full treatment
- `["implement", "review"]` — trivial change, just do it
- Any subset — router decides based on user intent

## Planner behavior at scope boundary

```
scope exhausted after explore:
  → AskUserQuestion: "What next?"
    - "Explore further" (re-run explore)
    - "Design a solution"
    - "Implement a fix"
    - "Done"
  → user picks → planner expands scope in DB → continues
```

No prompt between phases that are already in scope.

## Changes

### Task 1: Rename execute → implement

**Files:**
- Modify: `src/master/adapters/base.py` — rename `execute()` → `implement()`, `ExecutionResult` → `ImplementResult`
- Modify: `src/master/adapters/agent.py` — rename method
- Modify: `src/master/adapters/session.py` — rename method
- Modify: `src/master/adapters/api.py` — rename method
- Modify: `src/master/core/entities.py` — update DEFAULT_SCOPE
- Modify: `src/master/roles/planner.py` — update scope references
- Update: all adapter tests

### Task 2: Router returns scope directly

**Files:**
- Modify: `src/master/roles/master.py` — update routing prompt to return scope instead of kind
- Modify: `src/master/roles/master.py:_parse_item()` — parse scope from response
- Modify: `src/master/core/entities.py` — RouteResult gets `scope` field instead of `kind`
- Modify: `src/master/app.py` — create Task with scope from route, no kind
- Update: router tests

### Task 3: Remove TaskKind

**Files:**
- Modify: `src/master/core/enums.py` — remove TaskKind enum
- Modify: `src/master/core/entities.py` — remove kind from Task, remove DEFAULT_SCOPE
- Modify: `src/master/db/schema.py` — drop kind column (migration: recreate table without it)
- Modify: `src/master/app.py` — remove kind from task creation, queue display
- Modify: `src/master/roles/planner.py` — remove kind references
- Remove: `RouteAction.BRAINSTORM` from enum
- Update: all tests referencing TaskKind

### Task 4: Planner scope expansion

**Files:**
- Modify: `src/master/roles/planner.py` — after scope exhaustion, ask user what's next via ask_user
- Modify: `src/master/adapters/base.py` — add scope expansion options helper
- Test: scope expansion flow with mock adapter and inbox
