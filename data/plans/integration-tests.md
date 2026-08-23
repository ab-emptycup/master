# Integration & E2E Test Infrastructure

Real tests that exercise the full adapter pipeline against actual LLM
responses. Transport-level recording/replay makes them deterministic
for CI while keeping the adapter code real.

## Design

### Layers

1. **Integration tests** — MasterApp with real adapters, real DB, real
   git, mocked TUI. Direct Anthropic API (cheap, fast).
2. **E2E tests** — Full OpenCode stack. Slow, on demand.

Start with integration tests only. E2E comes later.

### Canonical test project

```
tests/fixtures/calculator/
  calc.py          # add, subtract, multiply — no divide
  test_calc.py     # tests for existing functions
  README.md
```

Copied into `tmp_path` + `git init` per test. Workers modify it.
Assertions verify git state + file contents.

### Recording/replay

`TransportRecorder` wraps each adapter's LLM call site:

| Adapter | Wrap point | Key |
|---|---|---|
| SessionAdapter | `pool.send(prompt) → response` | Hash of (system, prompt) |
| APIAdapter | `messages.create(messages) → response` | Hash of (model, messages) |
| AgentAdapter | SDK `query(prompt)` → response stream | Sequence index |

Modes via `TEST_MODE` env var:
- `replay` (default) — replays from `tests/recordings/{adapter}/`
- `record` — real LLM + saves recordings
- `live` — real LLM, no save

Everything except the LLM response runs for real — git, DB, events,
state transitions, worktree operations.

Storage: one JSONL file per test per adapter in `tests/recordings/`.

### Test harness

```python
class IntegrationHarness:
    """MasterApp with real adapter, real DB, real git, mocked TUI."""

    async def route(text) -> list[RouteResult]
    async def run_task(summary, project) -> TaskResult
    async def events(types=None) -> list[EventRecord]
    async def task_status(task_id) -> TaskStatus
    async def answer_inbox(card_id, answers)
    def git_log(repo_path) -> list[str]
    def files_in(repo_path) -> list[str]
```

### Test matrix

21 tests × 3 adapters. Every cell has concrete assertions.
API adapter tests failure/cleanup paths where it can't implement.

#### Routing (5 tests × 3 adapters = 15)

| # | Test | Events asserted |
|---|---|---|
| 1 | Question → answer in stream | INPUT_RECEIVED → MASTER_ANSWER |
| 2 | Task → correct project (rule match) | INPUT_RECEIVED → INPUT_ROUTED (method=rule) |
| 3 | Ambiguous → LLM classifies | INPUT_RECEIVED → INPUT_ROUTED (method=llm) |
| 4 | Clarification | INPUT_RECEIVED → MASTER_CLARIFY |
| 5 | Feedback → delivered to agent | INPUT_RECEIVED → TASK_FEEDBACK |

#### Planning (3 tests × 3 adapters = 9)

| # | Test | State transitions | Events |
|---|---|---|---|
| 6 | Full pipeline (happy path) | QUEUED→PLANNING→RUNNING→REVIEWING→INTEGRATING→DONE | Full event sequence from RESEARCH_STARTED through TASK_COMPLETED |
| 7 | Already done | QUEUED→PLANNING→DONE | RESEARCH_STARTED → RESEARCH_COMPLETE → TASK_COMPLETED |
| 8 | Plan briefs include tests | QUEUED→PLANNING | PLAN_CREATED with briefs containing test mention |

#### Execution (3 tests × 3 adapters = 9)

| # | Test | State transitions | Events |
|---|---|---|---|
| 9 | Implement failure | QUEUED→PLANNING→RUNNING→FAILED | TASK_FAILED |
| 10 | Verify commits in worktree | QUEUED→...→RUNNING | WORKER_STARTED → WORKER_COMPLETE, git log shows commits |
| 11 | Rebase + merge into main | ...→INTEGRATING→DONE | REBASE_STARTED → MERGE_COMPLETE → CLEANUP_COMPLETE, files on main |

#### Review (2 tests × 3 adapters = 6)

| # | Test | State transitions | Events |
|---|---|---|---|
| 12 | Review → rework → approve | REVIEWING→RUNNING→REVIEWING→INTEGRATING→DONE | REVIEW_STARTED → REVIEW_FAILED → REVIEW_STARTED → REVIEW_PASSED |
| 13 | Rework exhausted → fail | REVIEWING→RUNNING→REVIEWING→FAILED | 3× (REVIEW_STARTED → REVIEW_FAILED) → TASK_FAILED |

#### User interaction (3 tests × 3 adapters = 9)

| # | Test | State transitions | Events |
|---|---|---|---|
| 14 | User input during planning | PLANNING→WAITING→PLANNING | QUESTIONS_QUEUED → QUESTIONS_ANSWERED |
| 15 | Worker escalation → recovery | RUNNING (worker blocked) | WORKER_ESCALATION → QUESTIONS_QUEUED → QUESTIONS_ANSWERED → WORKER_STARTED |
| 16 | send_feedback mid-execution | (no state change) | Verify feedback reaches adapter |

#### Orchestration (3 tests × 3 adapters = 9)

| # | Test | State transitions | Events |
|---|---|---|---|
| 17 | Concurrent tasks | Two QUEUED→...→DONE | Two complete event sequences |
| 18 | Cancellation | ...→CANCELLED | TASK_CANCELLED |
| 19 | Crash/exception | ...→FAILED | TASK_FAILED with error |

#### Scope (2 tests × 3 adapters = 6)

| # | Test | State transitions | Events |
|---|---|---|---|
| 20 | Scope expansion | PLANNING→WAITING→RUNNING→DONE | Scope question + subsequent phase events |
| 21 | API graceful failure | QUEUED→PLANNING→RUNNING→FAILED | TASK_FAILED (implement not supported) |

### File structure

```
tests/
  integration/
    __init__.py
    conftest.py           # fixtures: harness, project setup, recorder
    harness.py            # IntegrationHarness class
    recorder.py           # TransportRecorder
    test_routing.py       # tests 1-5
    test_pipeline.py      # tests 6-8
    test_execution.py     # tests 9-11
    test_review.py        # tests 12-13
    test_interaction.py   # tests 14-16
    test_orchestration.py # tests 17-19
    test_scope.py         # tests 20-21
  fixtures/
    calculator/
      calc.py
      test_calc.py
      README.md
  recordings/
    session/              # recorded JSONL per test
    api/
    agent/
```
