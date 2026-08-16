# E2E Regression Testing

Deterministic end-to-end regression suite for the Master Orchestrator.
Exercises every flow from user input to task completion using real git and
a fake OpenCode server. No LLM calls. No network. Fully reproducible.

## Architecture

```
┌─ Scenario Scripts ─────────────────────────────────────┐
│ Each test = inputs + response scripts + assertions     │
├─ Test Harness ─────────────────────────────────────────┤
│ Creates repos, starts fake server, drives orchestrator │
├─ Fake OpenCode Server ─────────────────────────────────┤
│ HTTP server implementing 9 ACP endpoints               │
│ Mode: scripted | replay | record                       │
└────────────────────────────────────────────────────────┘
```

**Boundaries:**
- Real git operations (repos, commits, rebase, merge) in `tmp_path`
- Real SQLite database
- Real event bus, inbox, stream renderer
- Fake OpenCode server (the single external mock boundary)

**Assertions against four surfaces:**
- SQLite state (tasks, workers, inbox, experiences, learnings)
- Git state (files, branches, merge history, worktrees)
- Event log (event types, ordering, data payloads)
- Stream output (formatted text, color codes, alignment)

## OpenCode ACP Endpoints

The mock boundary. FakeOpenCodeServer implements all 9.

| Method | Path | Purpose | Key fields |
|--------|------|---------|------------|
| GET | `/global/health` | Health check | `{"healthy": bool, "version": str}` |
| POST | `/session` | Create session | req: `{"title": str}` → resp: `{"id": str}` |
| POST | `/session/{id}/message` | Synchronous prompt | req: `{"parts": [...], "system"?: str, "format"?: {...}}` → resp: `{"parts": [...], "info"?: {...}}` |
| POST | `/session/{id}/prompt_async` | Async prompt | same as message, no response body |
| GET | `/session/{id}/message` | Get messages | `?limit=N` → `[{"info": {...}, "parts": [...]}]` |
| POST | `/session/{id}/abort` | Abort session | empty |
| DELETE | `/session/{id}` | Delete session | empty |
| GET | `/session/status` | All session statuses | `{session_id: {"type": str}}` |
| GET | `/event` | SSE event stream | `data: {json}\n\n` |

## File Structure

```
tests/
  e2e/
    conftest.py          — shared fixtures, pytest markers
    server.py            — FakeOpenCodeServer (scripted + replay)
    recorder.py          — record mode proxy, JSONL storage
    harness.py           — TestHarness (repos, orchestrator, assertions)
    scenarios.py         — Scenario, RepoSpec, InboxAnswer models
    builders.py          — response builders (route_to, plan_with, etc.)
    recordings/          — recorded real interactions (JSONL)
    test_core_flows.py   — scenarios 1-5
    test_escalation.py   — scenarios 6-11
    test_multitask.py    — scenarios 12-14
    test_routing.py      — scenarios 15-17
    test_inbox.py        — scenarios 18-19
    test_recovery.py     — scenarios 20-22
    test_intelligence.py — scenarios 23-25
    test_stream.py       — scenario 26
```

## FakeOpenCodeServer

```python
class FakeOpenCodeServer:
    mode: Literal["scripted", "replay", "record"]

    # Scripted: ordered list of responses per role
    scripts: dict[Role, list[ScriptedResponse]]

    # Replay: load from JSONL recording
    recording: Path

    # Record: proxy to real upstream, capture pairs
    upstream: str

    # Shared across all modes
    requests: list[CapturedRequest]
    sessions: dict[str, SessionState]   # tracks created sessions + their role
    port: int                           # random available port
```

### Scripted Mode

Response lookup by session role + prompt content:

1. Find session's role from `sessions` dict (set when session is created via system prompt or title heuristic)
2. Walk `scripts[role]` in order
3. First entry whose `pattern` matches the prompt text wins
4. Remove matched entry (each response is consumed once)
5. Unmatched requests return a generic acknowledgment: `{"parts": [{"type": "text", "text": "ok"}]}`

```python
@dataclass(frozen=True, slots=True)
class ScriptedResponse:
    pattern: str | None     # regex or None (matches anything)
    response: dict          # full ACP response payload
    structured: dict | None # if set, returned via info.structured
```

### Replay Mode

1. Load JSONL file: each line is `{"role": str, "prompt_hash": str, "request": dict, "response": dict}`
2. On incoming request, compute prompt hash
3. Exact match → return recorded response
4. No match → fall back to scripted mode (allows hybrid replay + scripted)

### Record Mode

1. Proxy all requests to `upstream` URL
2. Capture every request/response pair
3. On stop, write pairs to JSONL file at `recording` path
4. The recording bootstraps future replay scenarios

## TestHarness

```python
class TestHarness:
    def __init__(self, tmp_path: Path): ...

    # Lifecycle
    async def setup(self, scenario: Scenario) -> None
    async def teardown(self) -> None

    # User actions
    async def send(self, text: str) -> None
    async def answer(self, card_id: str, answers: list) -> None

    # Waiting
    async def wait_for(self, condition: Callable, timeout: float = 30) -> None
    async def wait_task_done(self, name: str, timeout: float = 60) -> None
    async def wait_inbox(self, task: str, timeout: float = 30) -> str  # returns card_id

    # State access
    @property
    def store(self) -> Store            # direct SQLite access
    @property
    def events(self) -> list[EventRecord]
    @property
    def stream_output(self) -> list[str]  # captured formatted stream lines
```

### Setup Sequence

1. Create git repos from `scenario.repos` in `tmp_path/repos/{name}/`
2. `git init`, commit initial files
3. Write `master.toml` from `scenario.config` to `tmp_path/master.toml`
4. Create SQLite database at `tmp_path/master.db`
5. Start `FakeOpenCodeServer` with `scenario.responses`
6. Instantiate full orchestrator: `Master`, `SessionPool` (pointed at fake server), `EventBus`, `Store`
7. Start orchestrator event loop

### Assertion Helpers

All raise `AssertionError` with descriptive messages on failure.

**Task state:**
- `assert_task_done(name)` — task with matching summary has status `done`
- `assert_task_failed(name)` — status `failed`
- `assert_task_status(name, status)` — any status

**Git state:**
- `assert_file_contains(repo, path, content)` — file exists on main with substring
- `assert_file_exists(repo, path)` — file exists on main
- `assert_no_merge_commits(repo)` — all commits on main are non-merge (single parent)
- `assert_branches_cleaned(repo)` — no `m/` branches remain
- `assert_worktree_cleaned(repo)` — no `.worktrees/` directories remain

**Events:**
- `assert_event(event_type, **match)` — at least one event of type with matching data fields
- `assert_event_sequence(*event_types)` — events appear in this order (not necessarily contiguous)
- `assert_no_event(event_type)` — no events of this type

**Stream:**
- `assert_stream(*fragments)` — each fragment appears in at least one stream line
- `assert_stream_excludes(*fragments)` — none of these appear in any stream line
- `assert_stream_line(pattern)` — at least one line matches regex

**Inbox:**
- `assert_inbox_empty()` — no pending items
- `assert_inbox_has(task, question_count)` — pending card for task with N questions

**Intelligence:**
- `assert_experience(category, content_match)` — experience row exists
- `assert_learning(content_match, confirmed)` — learning row with confirmation state

**Server:**
- `assert_request_count(role, count)` — fake server received N requests for role
- `assert_no_requests(role)` — no requests sent for role (e.g., no LLM fallback)

## Scenario Model

```python
@dataclass(frozen=True, slots=True)
class RepoSpec:
    files: dict[str, str]
    commits: list[str] | None = None

@dataclass(frozen=True, slots=True)
class InboxAnswer:
    task: str
    answers: dict[int, str | int]  # question_index → option_index or typed string

@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    repos: dict[str, RepoSpec]
    config: dict
    inputs: list[str | InboxAnswer]
    responses: dict[Role, list[ScriptedResponse]]
    assertions: list[Callable[[TestHarness], None]]
```

## Response Builders

Each returns a valid ACP response payload dict.

### Routing

```python
def route_to(project: str, kind: str = "feature",
             title: str = "task", summary: str = "") -> dict
def route_conversation(response: str) -> dict
def route_clarify(question: str) -> dict
```

### Planning

```python
def plan_with(briefs: list[str]) -> dict
def plan_with_questions(questions: list[dict],
                        briefs: list[str]) -> dict
def plan_self_execute(file: str, content: str) -> dict
```

### Worker Execution

```python
def commit_file(path: str, content: str,
                message: str = "update") -> dict
def commit_files(files: dict[str, str],
                 message: str = "update") -> dict
def worker_escalate(type: str, message: str) -> dict
def worker_tests_pass() -> dict
def worker_tests_fail(output: str) -> dict
```

### Review

```python
def review_approve() -> dict
def review_reject(findings: list[str]) -> dict
```

### Integration

```python
def integrate_success() -> dict
def rebase_conflict(ours: str, theirs: str) -> dict
```

## Scenarios

### Core Flows

#### 1. single_worker_task

Full happy path.

**Setup:** One repo `myapp` with `main.py`.
**Config:** Single project, 1 max worker.
**Inputs:** `"add a greet function to myapp"`
**Responses:**
- Master: `route_to("myapp", kind="feature", title="add greet function")`
- Planner: `plan_with(briefs=["add greet() function to main.py"])`
- Worker: `commit_file("main.py", "def greet(): return 'hello'", "feat: add greet")`
- Worker (self-test): `worker_tests_pass()`
- Planner (review): `review_approve()`
- Planner (integrate): `integrate_success()`

**Assertions:**
- `assert_task_done("add greet function")`
- `assert_file_contains("myapp", "main.py", "def greet")`
- `assert_no_merge_commits("myapp")`
- `assert_branches_cleaned("myapp")`
- `assert_worktree_cleaned("myapp")`
- `assert_event_sequence(task_created, task_started, plan_created, worker_started, worker_complete, review_passed, merge_complete, task_completed)`
- `assert_stream("✓ myapp", "merged")`

#### 2. multi_worker_parallel

Three workers on independent files, concurrent execution.

**Setup:** Repo `webapp` with `routes.py`, `models.py`, `utils.py`.
**Config:** max_workers=4.
**Inputs:** `"add input validation to webapp"`
**Responses:**
- Master: `route_to("webapp")`
- Planner: `plan_with(briefs=["validate routes.py inputs", "add model validators to models.py", "add sanitize helper to utils.py"])`
- Worker 1: `commit_file("routes.py", ..., "feat: validate route inputs")`
- Worker 2: `commit_file("models.py", ..., "feat: add model validators")`
- Worker 3: `commit_file("utils.py", ..., "feat: add sanitize helper")`
- All workers: `worker_tests_pass()`
- Planner: `review_approve()`
- Planner: `integrate_success()`

**Assertions:**
- `assert_task_done("add input validation")`
- `assert_file_exists("webapp", "routes.py")`
- `assert_file_exists("webapp", "models.py")`
- `assert_file_exists("webapp", "utils.py")`
- `assert_no_merge_commits("webapp")`
- 3 `worker_started` events, 3 `worker_complete` events
- `assert_stream("webapp", "3 workers planned")`

**Verifies:** Workers run concurrently in same worktree without conflicts.

#### 3. multi_worker_serialized

Two workers touching the same file. Planner serializes them.

**Setup:** Repo `api` with `handlers.py`.
**Config:** max_workers=4.
**Inputs:** `"refactor api handlers"`
**Responses:**
- Master: `route_to("api")`
- Planner: `plan_with(briefs=["refactor GET handlers in handlers.py", "refactor POST handlers in handlers.py"])` with conflict annotation
- Worker 1 (runs first): `commit_file("handlers.py", ..., "refactor: GET handlers")`
- Worker 2 (runs after 1 completes): `commit_file("handlers.py", ..., "refactor: POST handlers")`
- Both: `worker_tests_pass()`
- Planner: `review_approve()`
- Planner: `integrate_success()`

**Assertions:**
- `assert_task_done("refactor api handlers")`
- Worker 1 `worker_complete` event timestamp < Worker 2 `worker_started` event timestamp
- `assert_no_merge_commits("api")`

**Verifies:** Planner correctly identifies file conflict and serializes workers.

#### 4. planner_self_executes

Trivial change. Planner skips workers.

**Setup:** Repo `lib` with `config.py` containing `VERSION = "1.0"`.
**Inputs:** `"bump version to 1.1 in lib"`
**Responses:**
- Master: `route_to("lib")`
- Planner: `plan_self_execute("config.py", 'VERSION = "1.1"')`

**Assertions:**
- `assert_task_done("bump version")`
- `assert_file_contains("lib", "config.py", 'VERSION = "1.1"')`
- `assert_no_requests(Role.WORKER)` — no worker sessions created
- `assert_event(planner_self_executed)`
- `assert_no_event(worker_started)`

**Verifies:** Trivial tasks bypass worker machinery entirely.

#### 5. brainstorming_flow

Research → inbox questions → user answers → follow-ups → plan → execute.

**Setup:** Repo `backend` with `app.py`, `db.py`.
**Config:** Single project.
**Inputs:**
1. `"add authentication to backend"`
2. `InboxAnswer(task="add authentication", answers={0: 0, 1: 1})` — pick recommended for Q1, non-default for Q2

**Responses:**
- Master: `route_to("backend", kind="feature")`
- Planner (research): response indicating codebase explored
- Planner (questions): `plan_with_questions(questions=[{"text": "Session storage?", "options": ["JWT", "opaque"], "recommended": 0}, {"text": "Token expiry?", "options": ["1h", "24h"], "recommended": 0}], briefs=["implement JWT auth in app.py", "add session table to db.py"])`
- Worker 1: `commit_file("app.py", ..., "feat: JWT auth")`
- Worker 2: `commit_file("db.py", ..., "feat: session table")`
- Both: `worker_tests_pass()`
- Planner: `review_approve()`
- Planner: `integrate_success()`

**Assertions:**
- `assert_event(questions_queued)`
- `assert_event(questions_answered)`
- `assert_task_done("add authentication")`
- `assert_stream("?", "2 questions waiting")`

**Verifies:** Full brainstorming lifecycle including inbox interaction.

### Escalation & Recovery

#### 6. worker_needs_clarification

**Setup:** Repo `svc` with `api.py`.
**Inputs:** `"add pagination to svc"`
**Responses:**
- Master: `route_to("svc")`
- Planner: `plan_with(briefs=["add pagination to api.py"])`
- Worker: `worker_escalate("need_clarification", "cursor or offset pagination?")`
- Planner (answers worker): response with clarification
- Worker (resumes): `commit_file("api.py", ..., "feat: cursor pagination")`
- Worker: `worker_tests_pass()`
- Planner: `review_approve()`, `integrate_success()`

**Assertions:**
- `assert_event(worker_escalation, data__type="need_clarification")`
- `assert_task_done("add pagination")`

**Verifies:** Planner handles worker clarification without forwarding to user.

#### 7. worker_scope_larger

**Setup:** Repo `core` with `engine.py`.
**Inputs:** `"optimize query engine in core"`
**Responses:**
- Master: `route_to("core")`
- Planner: `plan_with(briefs=["optimize engine.py queries"])`
- Worker 1: `worker_escalate("scope_larger_than_expected", "need to refactor index layer too")`
- Planner (re-plans): `plan_with(briefs=["optimize engine.py queries", "refactor index layer"])`
- Worker 1 (resumes): `commit_file("engine.py", ...)`
- Worker 2 (new): `commit_file("index.py", ...)`
- Both: `worker_tests_pass()`
- Planner: `review_approve()`, `integrate_success()`

**Assertions:**
- `assert_event(worker_escalation, data__type="scope_larger_than_expected")`
- `assert_event(plan_revised)`
- `assert_task_done("optimize query engine")`
- 2 `worker_complete` events

**Verifies:** Planner re-plans and spawns additional worker on scope escalation.

#### 8. worker_tests_failing

**Setup:** Repo `pkg` with `calc.py`.
**Inputs:** `"add divide function to pkg"`
**Responses:**
- Master: `route_to("pkg")`
- Planner: `plan_with(briefs=["add divide() to calc.py"])`
- Worker attempt 1: `worker_tests_fail("ZeroDivisionError in test_divide")`
- Worker attempt 2: `worker_tests_fail("ZeroDivisionError in test_divide")`
- Worker attempt 3: `worker_tests_fail("ZeroDivisionError in test_divide")`

**Assertions:**
- `assert_task_failed("add divide function")`
- `assert_event(worker_failed)`
- `assert_stream("✗ pkg", "failed")`
- 3 `worker_progress` events with test failure data

**Verifies:** Worker retries 3x then fails. Task marked failed.

#### 9. rebase_conflict

**Setup:** Repo `app` with `config.py`. After initial commit, create a second commit on main that modifies `config.py` (simulates base advancing during execution).
**Inputs:** `"update config defaults in app"`
**Responses:**
- Master: `route_to("app")`
- Planner: `plan_with(briefs=["update config.py defaults"])`
- Worker: `commit_file("config.py", ..., "feat: new defaults")`
- Worker: `worker_tests_pass()`
- Planner: `review_approve()`
- Planner (rebase): `rebase_conflict("new defaults", "base config change")`
- Planner (resolves): `integrate_success()`

**Assertions:**
- `assert_event(rebase_conflict)`
- `assert_event(rebase_resolved)`
- `assert_task_done("update config defaults")`
- `assert_stream("rebase conflict")`
- `assert_no_merge_commits("app")`

**Verifies:** Rebase conflict detected, planner resolves, final result is clean fast-forward.

#### 10. review_rejects_work

**Setup:** Repo `auth` with `login.py`.
**Inputs:** `"add rate limiting to auth"`
**Responses:**
- Master: `route_to("auth")`
- Planner: `plan_with(briefs=["add rate limiter to login.py"])`
- Worker (first attempt): `commit_file("login.py", ..., "feat: rate limiting")`
- Worker: `worker_tests_pass()`
- Planner (review): `review_reject(findings=["rate limit counter resets on restart"])`
- Worker (re-engaged, fixes): `commit_file("login.py", ..., "fix: persist rate limit counter")`
- Worker: `worker_tests_pass()`
- Planner (re-review): `review_approve()`
- Planner: `integrate_success()`

**Assertions:**
- `assert_event(review_failed)`
- `assert_event(rework_requested)`
- 2 `worker_complete` events (original + fix)
- `assert_task_done("add rate limiting")`

**Verifies:** Worker re-engaged (not recreated) after review rejection. Same session used for fix.

#### 11. review_reveals_gaps

**Setup:** Repo `api` with `routes.py`, `middleware.py`.
**Inputs:** `"add CORS support to api"`
**Responses:**
- Master: `route_to("api")`
- Planner: `plan_with(briefs=["add CORS headers to routes.py"])`
- Worker 1: `commit_file("routes.py", ..., "feat: CORS headers")`
- Worker 1: `worker_tests_pass()`
- Planner (review): `review_reject(findings=["missing CORS middleware for preflight"])` + spawns new worker
- Worker 2 (new): `commit_file("middleware.py", ..., "feat: CORS preflight middleware")`
- Worker 2: `worker_tests_pass()`
- Planner (re-review): `review_approve()`
- Planner: `integrate_success()`

**Assertions:**
- `assert_event(review_failed)`
- `assert_event(rework_requested)`
- `assert_task_done("add CORS support")`
- `assert_file_exists("api", "middleware.py")`
- 2 distinct `worker_started` events

**Verifies:** Planner spawns additional worker when review reveals missing work.

### Multi-task & Routing

#### 12. concurrent_tasks

**Setup:** Two repos: `frontend` with `app.js`, `backend` with `server.py`. Two projects in config.
**Config:** max_total_workers=4.
**Inputs:** `"add dark mode to frontend"`, then immediately `"add health check to backend"`
**Responses:** Separate response scripts per project, each with plan→worker→review→integrate.

**Assertions:**
- `assert_task_done("add dark mode")`
- `assert_task_done("add health check")`
- `assert_file_contains("frontend", "app.js", "dark")`
- `assert_file_contains("backend", "server.py", "health")`
- Both tasks have overlapping `worker_started`/`worker_complete` timestamps (ran concurrently)

**Verifies:** Independent projects execute simultaneously without interference.

#### 13. worker_pool_contention

**Setup:** Three repos. Config: max_total_workers=2.
**Inputs:** Three tasks in rapid succession.
**Responses:** Each task needs 1 worker. Third task must wait.

**Assertions:**
- All 3 tasks reach `done`
- At no point do more than 2 `worker_started` events exist without corresponding `worker_complete` events
- `assert_event_sequence(worker_started, worker_started, worker_complete, worker_started)` — third starts only after one finishes

**Verifies:** Global worker limit enforced. Queued tasks resume when slots free.

#### 14. input_batching

**Setup:** Repo `app` with `main.py`. Config: batch_window=1.0.
**Inputs:** 3 inputs sent within 100ms of each other.
**Responses:**
- Master: single `route_to("app")` (receives batched input)

**Assertions:**
- `assert_event("input_batched")` with data showing 3 inputs consolidated
- Only 1 `input_routed` event (not 3)

**Verifies:** Rapid-fire inputs batched within the 1s window before routing.

### Routing

#### 15. rule_based_routing

**Setup:** Repo `myapp`. Config: project aliases `["myapp", "app"]`.
**Inputs:** `"app: fix the login bug"`
**Responses:**
- Master: no LLM needed
- Planner: `plan_with(briefs=[...])`, etc.

**Assertions:**
- `assert_no_requests(Role.MASTER)` — no LLM session created for routing
- `assert_event(input_routed, data__project="myapp")`

**Verifies:** Alias match routes instantly without LLM fallback.

#### 16. llm_fallback_routing

**Setup:** Repo `myapp`. Config: project aliases `["myapp"]`.
**Inputs:** `"the login page has a bug"` (no alias match)
**Responses:**
- Master (LLM fallback): `route_to("myapp")`
- Planner: `plan_with(briefs=[...])`, etc.

**Assertions:**
- `assert_request_count(Role.MASTER, 1)` — LLM fallback used
- `assert_event(input_routed, data__project="myapp")`

**Verifies:** Ambiguous input falls through to LLM classification.

#### 17. routing_to_inbox

**Setup:** Two repos: `alpha`, `beta`. Both have aliases only for their own names.
**Inputs:**
1. `"fix the bug"` (ambiguous — no project indicator)
2. `InboxAnswer(task="fix the bug", answers={0: 0})` — user picks first project

**Responses:**
- Master (LLM fallback): `route_clarify("Which project: alpha or beta?")`

**Assertions:**
- `assert_inbox_has("fix the bug", 1)`
- After answer: `assert_event(input_routed, data__project="alpha")`

**Verifies:** Unresolvable ambiguity creates inbox question. User answer completes routing.

### Inbox

#### 18. compound_card_answered

**Setup:** Repo `shop` with `cart.py`, `payment.py`.
**Inputs:**
1. `"add checkout flow to shop"`
2. `InboxAnswer(task="add checkout", answers={0: 0, 1: 1, 2: 0})`

**Responses:**
- Master: `route_to("shop")`
- Planner: `plan_with_questions(questions=[{"text": "Payment provider?", "options": ["Stripe", "PayPal"], "recommended": 0}, {"text": "Guest checkout?", "options": ["yes", "no"], "recommended": 0}, {"text": "Cart persistence?", "options": ["session", "database"], "recommended": 0}], briefs=[...])`

**Assertions:**
- `assert_event(questions_queued)` with 3 questions
- `assert_event(questions_answered)`
- `assert_inbox_empty()` after answers
- `assert_task_done("add checkout")`

**Verifies:** Multiple questions in one card, all answered at once, planner proceeds.

#### 19. non_recommended_choice

**Setup:** Repo `api` with `auth.py`.
**Inputs:**
1. `"add auth to api"`
2. `InboxAnswer(task="add auth", answers={0: 1})` — picks option index 1 (non-recommended)

**Responses:**
- Master: `route_to("api")`
- Planner (questions): `plan_with_questions(questions=[{"text": "Auth method?", "options": ["JWT", "session cookies"], "recommended": 0}], briefs=["implement session cookie auth"])` — briefs adapt to choice
- Worker: `commit_file("auth.py", ..., "feat: session cookie auth")`
- Worker: `worker_tests_pass()`
- Planner: `review_approve()`, `integrate_success()`

**Assertions:**
- `assert_file_contains("api", "auth.py", "session")` — not JWT
- `assert_task_done("add auth")`

**Verifies:** Planner adapts plan when user picks non-recommended option.

### Crash Recovery

#### 20. crash_during_planning

**Setup:** Repo `svc` with `main.py`.
**Inputs:** `"add caching to svc"`

**Sequence:**
1. Start orchestrator, send input
2. Wait for `research_started` event
3. Kill orchestrator (simulate crash)
4. Restart orchestrator with same SQLite database and repos
5. Verify planner resumes

**Assertions:**
- `assert_event_sequence(task_started, research_started)` — pre-crash
- After restart: `assert_task_done("add caching")` — planner resumed and completed
- No duplicate `task_created` events

**Verifies:** Planner resumes from event log after crash during planning phase.

#### 21. crash_during_execution

**Setup:** Repo `app` with `main.py`.
**Inputs:** `"refactor app main"`

**Sequence:**
1. Start orchestrator, send input
2. Wait for `worker_started` event
3. Kill orchestrator
4. Restart with same state
5. Worker session re-engaged (same context)

**Assertions:**
- After restart: `assert_task_done("refactor app main")`
- Worker re-engaged (not new `session_created` for same worker)

**Verifies:** Workers re-engaged after crash during execution.

#### 22. uncommitted_worktree

**Setup:** Repo `lib` with `core.py`.

**Sequence:**
1. Start orchestrator, begin task
2. Worker makes file changes but hasn't committed
3. Kill orchestrator
4. Restart — system detects uncommitted changes in worktree
5. Orchestrator creates inbox question: "continue or discard?"
6. User answers: continue

**Assertions:**
- `assert_inbox_has("uncommitted changes", 1)` — user prompted
- After answer: task resumes
- Worker changes preserved (not lost)

**Verifies:** Uncommitted worktree state detected and user prompted on restart.

### Intelligence

#### 23. experience_recorded

**Setup:** Repo `app` with `main.py`. Run a task, then simulate user correction.
**Inputs:**
1. `"add logging to app"` — task runs to completion
2. `"that logging should use structured format, not plain text"` — user correction

**Assertions:**
- `assert_experience("correction", "structured format")`
- Experience has `role=worker`, `project=app`

**Verifies:** User corrections captured as experience with correct role and project.

#### 24. learning_extracted

**Setup:** Pre-populate experiences table with 2 similar entries about test patterns.

**Sequence:**
1. Record a third similar experience (triggers extraction)
2. System detects pattern across 3 experiences
3. Candidate learning added to inbox
4. User confirms

**Assertions:**
- `assert_inbox_has("learning", 1)` — confirmation question
- After confirmation: `assert_learning("always use pytest fixtures", confirmed=True)`
- Learning has `source_experience_ids` linking to all 3

**Verifies:** Pattern detection across experiences, user confirmation flow.

#### 25. learning_applied

**Setup:** Pre-populate learnings table with one confirmed learning for the planner role.
**Inputs:** `"add tests to app"`

**Assertions:**
- Planner session's system prompt (captured by fake server) contains the learning text
- `assert_request_count(Role.PLANNER, 1)` — planner was called
- Fake server's captured request for planner includes learning in system prompt

**Verifies:** Active learnings injected into role system prompts.

### Stream Format

#### 26. stream_output_format

**Setup:** Run a task that produces all stream event types.

**Assertions:**
- Colon alignment: all `:` characters in stream output at same column
- Color codes present: cyan for planner choices, green for completions, red for failures, yellow for attention
- Hidden events: no session lifecycle, no file paths in worker progress, no branch names, no event IDs
- Visible events: planner choices, worker count, deviations, merge result, task completion
- No line wrapping: every stream line fits expected terminal width

**Verifies:** Stream format matches spec exactly.

## Shared Fixtures

```python
# conftest.py

@pytest.fixture
async def harness(tmp_path):
    h = TestHarness(tmp_path)
    yield h
    await h.teardown()

@pytest.fixture
def simple_repo():
    return RepoSpec(files={"main.py": "# placeholder"})

@pytest.fixture
def two_project_config():
    return {
        "max_total_workers": 4,
        "projects": [
            {"name": "alpha", "path": "repos/alpha", "aliases": ["alpha"]},
            {"name": "beta", "path": "repos/beta", "aliases": ["beta"]},
        ],
    }
```

## Conventions

- All e2e tests marked with `@pytest.mark.e2e`
- Timeout per test: 60s default (override with `@pytest.mark.timeout(N)`)
- Recovery tests may need 120s
- Tests create all state in `tmp_path` — no shared filesystem state
- Fake server binds to `127.0.0.1:0` (OS-assigned port)
- Tests must not depend on execution order
