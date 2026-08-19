# Brainstorming Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add brainstorming as a first-class workflow in Master — multi-round research→question→answer sessions that produce design specs, with a new Inputs panel in the TUI.

**Architecture:** BrainstormSession is a new entity alongside Task. A BrainstormRunner drives the round loop via an OpenCode session with a RESEARCHER role. The TUI gets a new 50/50 layout with a unified Inputs panel that handles both brainstorm cards and task inbox cards. Preference learning uses the existing learnings infrastructure.

**Tech Stack:** Python 3.11+, Textual, aiosqlite, pytest, pytest-asyncio (auto mode)

**Spec:** `data/plans/brainstorming.md`

## Global Constraints

- All dataclasses: `frozen=True, slots=True`
- All enums: `StrEnum`
- Async everywhere — no blocking calls
- All tests are fast unit tests — no network, no LLM, mock the OpenCode boundary
- Atomic file writes for state persistence
- `asyncio_mode = "auto"` in pytest — no `@pytest.mark.asyncio` needed

---

### Task 1: Enums and Entities

**Files:**
- Modify: `src/master/core/enums.py`
- Modify: `src/master/core/entities.py`
- Modify: `tests/test_entities.py`

**Interfaces:**
- Produces: `BrainstormStatus` enum (`RESEARCHING`, `WAITING`, `DRAFTING`, `REVIEW`, `DONE`, `CANCELLED`)
- Produces: `VALID_BRAINSTORM_TRANSITIONS` dict
- Produces: `RouteAction.BRAINSTORM`
- Produces: `Role.RESEARCHER`
- Produces: `BrainstormSession(session_id, project, topic, status, created_at, updated_at)` entity
- Produces: `BrainstormRound(round_id, session_id, round_number, context, questions, answers, created_at, answered_at)` entity
- Produces: `Question.descriptions` field (backward-compatible default `()`)
- Produces: `ReviewCard(id, session_id, section_title, content, feedback, status, created_at, updated_at)` entity
- Produces: `CompoundCard.context` field (default `""`)
- Produces: `CompoundCard.source_type` field (default `"task"`)
- Produces: `CompoundCard.session_id` field (default `None`)

- [ ] **Step 1: Write failing tests for new enums**

```python
# tests/test_entities.py — append these tests

def test_brainstorm_status_values() -> None:
    from master.core.enums import BrainstormStatus
    expected = {"researching", "waiting", "drafting", "review", "done", "cancelled"}
    assert {s.value for s in BrainstormStatus} == expected


def test_brainstorm_transitions_cover_all_statuses() -> None:
    from master.core.enums import BrainstormStatus, VALID_BRAINSTORM_TRANSITIONS
    assert set(VALID_BRAINSTORM_TRANSITIONS.keys()) == set(BrainstormStatus)


def test_brainstorm_terminal_statuses() -> None:
    from master.core.enums import BrainstormStatus, VALID_BRAINSTORM_TRANSITIONS
    assert VALID_BRAINSTORM_TRANSITIONS[BrainstormStatus.DONE] == set()
    assert VALID_BRAINSTORM_TRANSITIONS[BrainstormStatus.CANCELLED] == set()


def test_brainstorm_researching_can_go_to_waiting() -> None:
    from master.core.enums import BrainstormStatus, VALID_BRAINSTORM_TRANSITIONS
    assert BrainstormStatus.WAITING in VALID_BRAINSTORM_TRANSITIONS[BrainstormStatus.RESEARCHING]


def test_route_action_has_brainstorm() -> None:
    assert RouteAction.BRAINSTORM == "brainstorm"


def test_role_has_researcher() -> None:
    assert Role.RESEARCHER == "researcher"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_entities.py::test_brainstorm_status_values -v`
Expected: FAIL — `ImportError: cannot import name 'BrainstormStatus'`

- [ ] **Step 3: Implement enums in `src/master/core/enums.py`**

Add after `EscalationType`:

```python
class BrainstormStatus(StrEnum):
    RESEARCHING = "researching"
    WAITING = "waiting"
    DRAFTING = "drafting"
    REVIEW = "review"
    DONE = "done"
    CANCELLED = "cancelled"


VALID_BRAINSTORM_TRANSITIONS: dict[BrainstormStatus, set[BrainstormStatus]] = {
    BrainstormStatus.RESEARCHING: {BrainstormStatus.WAITING, BrainstormStatus.CANCELLED},
    BrainstormStatus.WAITING: {BrainstormStatus.RESEARCHING, BrainstormStatus.DRAFTING, BrainstormStatus.CANCELLED},
    BrainstormStatus.DRAFTING: {BrainstormStatus.REVIEW, BrainstormStatus.CANCELLED},
    BrainstormStatus.REVIEW: {BrainstormStatus.DRAFTING, BrainstormStatus.DONE, BrainstormStatus.CANCELLED},
    BrainstormStatus.DONE: set(),
    BrainstormStatus.CANCELLED: set(),
}
```

Add `BRAINSTORM = "brainstorm"` to `RouteAction`.
Add `RESEARCHER = "researcher"` to `Role`.

- [ ] **Step 4: Run enum tests to verify they pass**

Run: `pytest tests/test_entities.py -k "brainstorm or researcher" -v`
Expected: All PASS

- [ ] **Step 5: Write failing tests for new entities**

```python
# tests/test_entities.py — append

def test_brainstorm_session_is_frozen() -> None:
    from master.core.entities import BrainstormSession
    from master.core.enums import BrainstormStatus
    s = BrainstormSession(
        session_id="bs-1", project="myapp", topic="caching",
        status=BrainstormStatus.RESEARCHING,
    )
    with pytest.raises(AttributeError):
        s.status = BrainstormStatus.WAITING


def test_brainstorm_round_defaults() -> None:
    from master.core.entities import BrainstormRound
    r = BrainstormRound(
        round_id="r-1", session_id="bs-1", round_number=1,
        context="found 3 patterns", questions=(),
    )
    assert r.answers == ()
    assert r.answered_at is None


def test_question_descriptions_default_empty() -> None:
    q = Question(text="Q?", options=("a", "b"), recommended=0)
    assert q.descriptions == ()


def test_question_descriptions_set() -> None:
    q = Question(
        text="Q?", options=("a", "b"),
        descriptions=("desc a", "desc b"), recommended=0,
    )
    assert q.descriptions == ("desc a", "desc b")


def test_compound_card_context_default_empty() -> None:
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(Question(text="Q?", options=("a",), recommended=0),),
    )
    assert card.context == ""
    assert card.source_type == "task"
    assert card.session_id is None


def test_review_card_is_frozen() -> None:
    from master.core.entities import ReviewCard
    from master.core.enums import InboxStatus
    card = ReviewCard(
        id="rc-1", session_id="bs-1",
        section_title="Data Flow", content="Cache entries are...",
    )
    assert card.status == InboxStatus.PENDING
    assert card.feedback == ""
    with pytest.raises(AttributeError):
        card.content = "changed"
```

- [ ] **Step 6: Run tests to verify they fail**

Run: `pytest tests/test_entities.py::test_brainstorm_session_is_frozen -v`
Expected: FAIL — `ImportError: cannot import name 'BrainstormSession'`

- [ ] **Step 7: Implement entities in `src/master/core/entities.py`**

Add `descriptions` field to `Question` (after `options`, before `recommended`):

```python
@dataclass(frozen=True, slots=True)
class Question:
    text: str
    options: tuple[str, ...]
    descriptions: tuple[str, ...] = ()
    recommended: int = -1
    multi_select: bool = False
    followups: dict[int, tuple[str, ...]] = field(default_factory=dict)
```

Note: changing `recommended` default from positional to `-1` requires updating existing call sites that pass `recommended` positionally. Check `tests/test_entities.py`, `tests/test_inbox.py`, `src/master/roles/planner.py` line 247. The `descriptions` field must be inserted AFTER `options` and BEFORE `recommended` to maintain field order. Since `descriptions` has a default, `recommended` must also have a default — change it to `recommended: int = -1` (meaning "no recommendation"). Update existing tests that create `Question` with positional `recommended=0` to use the keyword form.

Add `context`, `source_type`, `session_id` to `CompoundCard`:

```python
@dataclass(frozen=True, slots=True)
class CompoundCard:
    id: str
    task_id: str
    questions: tuple[Question, ...]
    answers: tuple[Answer, ...] = ()
    status: InboxStatus = InboxStatus.PENDING
    context: str = ""
    source_type: str = "task"
    session_id: str | None = None
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
```

Add new entities:

```python
@dataclass(frozen=True, slots=True)
class BrainstormSession:
    session_id: str
    project: str
    topic: str
    status: BrainstormStatus
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True, slots=True)
class BrainstormRound:
    round_id: str
    session_id: str
    round_number: int
    context: str
    questions: tuple[Question, ...] = ()
    answers: tuple[Answer, ...] = ()
    created_at: str = field(default_factory=_now)
    answered_at: str | None = None


@dataclass(frozen=True, slots=True)
class ReviewCard:
    id: str
    session_id: str
    section_title: str
    content: str
    feedback: str = ""
    status: InboxStatus = InboxStatus.PENDING
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
```

Add imports for `BrainstormStatus` at the top of entities.py.

- [ ] **Step 8: Fix existing tests that break from Question field order change**

The `descriptions` field is inserted between `options` and `recommended`. Existing code that creates `Question(text, options, recommended)` positionally will break. Fix by using keyword arguments:

In `tests/test_inbox.py` `_make_questions()`: change to `Question(text="Session storage?", options=("JWT", "opaque", "other"), recommended=0, ...)`.

In `tests/test_entities.py` `test_question_with_options_and_recommended`: use keyword form.

In `src/master/roles/planner.py` `_gather_input` line 247-253: already uses keyword form — verify.

- [ ] **Step 9: Run all tests to verify everything passes**

Run: `pytest tests/test_entities.py tests/test_inbox.py -v`
Expected: All PASS

- [ ] **Step 10: Commit**

```bash
git add src/master/core/enums.py src/master/core/entities.py tests/test_entities.py tests/test_inbox.py
git commit -m "feat: add brainstorm enums and entities"
```

---

### Task 2: Database Schema and InboxManager Extensions

**Files:**
- Modify: `src/master/db/schema.py`
- Modify: `src/master/inbox/manager.py`
- Create: `tests/test_brainstorm_db.py`
- Modify: `tests/test_inbox.py`

**Interfaces:**
- Consumes: `BrainstormSession`, `BrainstormRound`, `ReviewCard`, `CompoundCard.context/source_type/session_id` from Task 1
- Produces: `brainstorm_sessions` and `brainstorm_rounds` tables via schema migration
- Produces: `InboxManager.create_card(task_id, questions, context="", source_type="task", session_id=None)` — extended signature
- Produces: `InboxManager.create_review_card(session_id, section_title, content) -> str`
- Produces: `InboxManager.submit_review(card_id, feedback) -> None`
- Produces: `InboxManager.wait_for_review(card_id, timeout=None) -> str` — returns feedback ("" = approved)
- Produces: fixed `_answers_to_json` that serializes `selected_options`
- Produces: fixed `_answers_from_json` that deserializes `selected_options`
- Produces: `_questions_to_json` that serializes `descriptions`
- Produces: `_questions_from_json` that deserializes `descriptions`

- [ ] **Step 1: Write failing tests for schema migration**

```python
# tests/test_brainstorm_db.py

from __future__ import annotations

from pathlib import Path

import pytest

from master.db.store import Store
from master.db.schema import initialize


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    yield s
    await s.close()


async def test_brainstorm_sessions_table_exists(store: Store) -> None:
    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "researching"),
    )
    row = await store.fetch_one(
        "SELECT * FROM brainstorm_sessions WHERE id = ?", ("bs-1",)
    )
    assert row is not None
    assert row["project"] == "myapp"
    assert row["topic"] == "caching"


async def test_brainstorm_rounds_table_exists(store: Store) -> None:
    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "researching"),
    )
    await store.execute(
        "INSERT INTO brainstorm_rounds (id, session_id, round_number, context, questions) "
        "VALUES (?, ?, ?, ?, ?)",
        ("r-1", "bs-1", 1, "found patterns", "[]"),
    )
    row = await store.fetch_one(
        "SELECT * FROM brainstorm_rounds WHERE id = ?", ("r-1",)
    )
    assert row is not None
    assert row["session_id"] == "bs-1"
    assert row["round_number"] == 1


async def test_brainstorm_rounds_fk_enforced(store: Store) -> None:
    with pytest.raises(Exception):
        await store.execute(
            "INSERT INTO brainstorm_rounds (id, session_id, round_number, context, questions) "
            "VALUES (?, ?, ?, ?, ?)",
            ("r-1", "nonexistent", 1, "context", "[]"),
        )
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_brainstorm_db.py::test_brainstorm_sessions_table_exists -v`
Expected: FAIL — `OperationalError: no such table: brainstorm_sessions`

- [ ] **Step 3: Add schema tables in `src/master/db/schema.py`**

Bump `SCHEMA_VERSION` to 3. Add to `_TABLES`:

```sql
CREATE TABLE IF NOT EXISTS brainstorm_sessions (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    topic TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'researching',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE TABLE IF NOT EXISTS brainstorm_rounds (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES brainstorm_sessions(id),
    round_number INTEGER NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    questions TEXT NOT NULL DEFAULT '[]',
    answers TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    answered_at TEXT
);

CREATE TABLE IF NOT EXISTS review_cards (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES brainstorm_sessions(id),
    section_title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    feedback TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_brainstorm_rounds_session ON brainstorm_rounds(session_id);
CREATE INDEX IF NOT EXISTS idx_review_cards_session ON review_cards(session_id);
CREATE INDEX IF NOT EXISTS idx_review_cards_status ON review_cards(status);
```

Add migration for existing databases:

```python
_MIGRATIONS = {
    2: ["ALTER TABLE tasks ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0"],
    3: [
        "CREATE TABLE IF NOT EXISTS brainstorm_sessions (id TEXT PRIMARY KEY, project TEXT NOT NULL, topic TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'researching', created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')), updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')))",
        "CREATE TABLE IF NOT EXISTS brainstorm_rounds (id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES brainstorm_sessions(id), round_number INTEGER NOT NULL, context TEXT NOT NULL DEFAULT '', questions TEXT NOT NULL DEFAULT '[]', answers TEXT, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')), answered_at TEXT)",
        "CREATE TABLE IF NOT EXISTS review_cards (id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES brainstorm_sessions(id), section_title TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '', feedback TEXT, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')), updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now')))",
        "CREATE INDEX IF NOT EXISTS idx_brainstorm_rounds_session ON brainstorm_rounds(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_review_cards_session ON review_cards(session_id)",
        "CREATE INDEX IF NOT EXISTS idx_review_cards_status ON review_cards(status)",
    ],
}
```

- [ ] **Step 4: Run schema tests to verify they pass**

Run: `pytest tests/test_brainstorm_db.py -v`
Expected: All PASS

- [ ] **Step 5: Write failing tests for serialization fixes**

```python
# tests/test_inbox.py — append

async def test_answer_serialization_preserves_selected_options(inbox: InboxManager, store: Store) -> None:
    card_id = await inbox.create_card("task-1", _make_questions())
    answers = [
        Answer(question_index=0, selected_options=(0, 2), clarification="both"),
    ]
    await inbox.answer(card_id, answers)
    card = await inbox.get_card(card_id)
    assert card.answers[0].selected_options == (0, 2)
    assert card.answers[0].clarification == "both"


async def test_question_descriptions_round_trip(inbox: InboxManager) -> None:
    questions = [
        Question(
            text="Cache strategy?",
            options=("LRU", "Write-through"),
            descriptions=("Fast reads, stale risk", "Consistent, slower writes"),
            recommended=0,
        ),
    ]
    card_id = await inbox.create_card("task-1", questions)
    card = await inbox.get_card(card_id)
    assert card.questions[0].descriptions == ("Fast reads, stale risk", "Consistent, slower writes")


async def test_question_descriptions_default_round_trip(inbox: InboxManager) -> None:
    questions = [Question(text="Q?", options=("a", "b"), recommended=0)]
    card_id = await inbox.create_card("task-1", questions)
    card = await inbox.get_card(card_id)
    assert card.questions[0].descriptions == ()
```

- [ ] **Step 6: Run tests to verify they fail**

Run: `pytest tests/test_inbox.py::test_answer_serialization_preserves_selected_options -v`
Expected: FAIL — `selected_options` not in serialized output

- [ ] **Step 7: Fix serialization in `src/master/inbox/manager.py`**

Update `_questions_to_json` to include `descriptions` and `multi_select`:

```python
def _questions_to_json(questions: list[Question]) -> str:
    return json.dumps([
        {
            "text": q.text,
            "options": list(q.options),
            "descriptions": list(q.descriptions),
            "recommended": q.recommended,
            "multi_select": q.multi_select,
            "followups": {str(k): list(v) for k, v in q.followups.items()},
        }
        for q in questions
    ])
```

Update `_questions_from_json` to read `descriptions` and `multi_select`:

```python
def _questions_from_json(raw: str) -> tuple[Question, ...]:
    data = json.loads(raw)
    return tuple(
        Question(
            text=q["text"],
            options=tuple(q["options"]),
            descriptions=tuple(q.get("descriptions", ())),
            recommended=q.get("recommended", -1),
            multi_select=q.get("multi_select", False),
            followups={int(k): tuple(v) for k, v in q.get("followups", {}).items()},
        )
        for q in data
    )
```

Update `_answers_to_json` to include `selected_options`:

```python
def _answers_to_json(answers: list[Answer]) -> str:
    return json.dumps([
        {
            "question_index": a.question_index,
            "selected_option": a.selected_option,
            "selected_options": list(a.selected_options),
            "clarification": a.clarification,
        }
        for a in answers
    ])
```

Update `_answers_from_json` to read `selected_options`:

```python
def _answers_from_json(raw: str) -> tuple[Answer, ...]:
    data = json.loads(raw)
    return tuple(
        Answer(
            question_index=a["question_index"],
            selected_option=a.get("selected_option"),
            selected_options=tuple(a.get("selected_options", ())),
            clarification=a.get("clarification", ""),
        )
        for a in data
    )
```

- [ ] **Step 8: Run serialization tests to verify they pass**

Run: `pytest tests/test_inbox.py -v`
Expected: All PASS

- [ ] **Step 9: Write failing tests for extended create_card and review cards**

```python
# tests/test_inbox.py — append

async def test_create_card_with_context(inbox: InboxManager) -> None:
    card_id = await inbox.create_card(
        "task-1", _make_questions(),
        context="Research found 3 patterns",
        source_type="brainstorm",
        session_id="bs-1",
    )
    card = await inbox.get_card(card_id)
    assert card.context == "Research found 3 patterns"
    assert card.source_type == "brainstorm"
    assert card.session_id == "bs-1"


# tests/test_brainstorm_db.py — append

async def test_create_review_card(store: Store) -> None:
    from master.inbox.manager import InboxManager
    from master.events.bus import EventBus

    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "drafting"),
    )
    bus = EventBus(store)
    inbox = InboxManager(store, bus)
    card_id = await inbox.create_review_card("bs-1", "Data Flow", "Cache entries are...")
    assert isinstance(card_id, str)

    row = await store.fetch_one("SELECT * FROM review_cards WHERE id = ?", (card_id,))
    assert row is not None
    assert row["session_id"] == "bs-1"
    assert row["section_title"] == "Data Flow"
    assert row["content"] == "Cache entries are..."
    assert row["status"] == "pending"


async def test_submit_review_approve(store: Store) -> None:
    from master.inbox.manager import InboxManager
    from master.events.bus import EventBus

    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "drafting"),
    )
    bus = EventBus(store)
    inbox = InboxManager(store, bus)
    card_id = await inbox.create_review_card("bs-1", "Data Flow", "content")
    await inbox.submit_review(card_id, "")

    row = await store.fetch_one("SELECT * FROM review_cards WHERE id = ?", (card_id,))
    assert row["status"] == "answered"
    assert row["feedback"] == ""


async def test_submit_review_with_feedback(store: Store) -> None:
    from master.inbox.manager import InboxManager
    from master.events.bus import EventBus

    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "drafting"),
    )
    bus = EventBus(store)
    inbox = InboxManager(store, bus)
    card_id = await inbox.create_review_card("bs-1", "Data Flow", "content")
    await inbox.submit_review(card_id, "add error handling section")

    row = await store.fetch_one("SELECT * FROM review_cards WHERE id = ?", (card_id,))
    assert row["status"] == "answered"
    assert row["feedback"] == "add error handling section"


async def test_wait_for_review_resolves(store: Store) -> None:
    import asyncio
    from master.inbox.manager import InboxManager
    from master.events.bus import EventBus

    await store.execute(
        "INSERT INTO brainstorm_sessions (id, project, topic, status) "
        "VALUES (?, ?, ?, ?)",
        ("bs-1", "myapp", "caching", "drafting"),
    )
    bus = EventBus(store)
    inbox = InboxManager(store, bus)
    card_id = await inbox.create_review_card("bs-1", "Data Flow", "content")

    async def review_later():
        await asyncio.sleep(0.05)
        await inbox.submit_review(card_id, "looks good")

    asyncio.create_task(review_later())
    feedback = await inbox.wait_for_review(card_id, timeout=2.0)
    assert feedback == "looks good"
```

- [ ] **Step 10: Run tests to verify they fail**

Run: `pytest tests/test_inbox.py::test_create_card_with_context tests/test_brainstorm_db.py::test_create_review_card -v`
Expected: FAIL

- [ ] **Step 11: Implement InboxManager extensions**

Extend `create_card` signature to accept optional `context`, `source_type`, `session_id`. These are stored as extra JSON fields alongside the existing inbox row (add columns to inbox table, or store in a `metadata` JSON column — simpler: add columns `context TEXT DEFAULT ''`, `source_type TEXT DEFAULT 'task'`, `session_id TEXT` to inbox table in schema migration 3).

Actually, to avoid changing the inbox table schema, store these on the `CompoundCard` and serialize them into the existing questions JSON as a wrapper:

Better approach — add columns to inbox in migration 3:

```python
# Add to _MIGRATIONS[3]:
"ALTER TABLE inbox ADD COLUMN context TEXT NOT NULL DEFAULT ''",
"ALTER TABLE inbox ADD COLUMN source_type TEXT NOT NULL DEFAULT 'task'",
"ALTER TABLE inbox ADD COLUMN session_id TEXT",
```

Update `create_card`:

```python
async def create_card(
    self, task_id: str, questions: list[Question],
    context: str = "", source_type: str = "task", session_id: str | None = None,
) -> str:
    card_id = uuid4().hex[:12]
    questions_json = _questions_to_json(questions)
    await self._store.execute(
        "INSERT INTO inbox (id, task_id, questions, status, context, source_type, session_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (card_id, task_id, questions_json, InboxStatus.PENDING.value,
         context, source_type, session_id),
    )
    self._waiters[card_id] = asyncio.Event()
    await self._bus.emit(
        EventType.QUESTIONS_QUEUED,
        task_id=task_id,
        data={"card_id": card_id, "count": len(questions)},
    )
    return card_id
```

Update `_row_to_card` to populate the new fields.

Add review card methods:

```python
async def create_review_card(self, session_id: str, section_title: str, content: str) -> str:
    card_id = uuid4().hex[:12]
    await self._store.execute(
        "INSERT INTO review_cards (id, session_id, section_title, content, status) "
        "VALUES (?, ?, ?, ?, ?)",
        (card_id, session_id, section_title, content, InboxStatus.PENDING.value),
    )
    self._review_waiters[card_id] = asyncio.Event()
    return card_id

async def submit_review(self, card_id: str, feedback: str) -> None:
    await self._store.execute(
        "UPDATE review_cards SET feedback = ?, status = ?, "
        "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
        (feedback, InboxStatus.ANSWERED.value, card_id),
    )
    if card_id in self._review_waiters:
        self._review_waiters[card_id].set()
        self._review_waiters.pop(card_id, None)

async def wait_for_review(self, card_id: str, timeout: float | None = None) -> str:
    if card_id not in self._review_waiters:
        self._review_waiters[card_id] = asyncio.Event()
    event = self._review_waiters[card_id]
    row = await self._store.fetch_one(
        "SELECT status, feedback FROM review_cards WHERE id = ?", (card_id,)
    )
    if row and row["status"] == InboxStatus.ANSWERED.value:
        self._review_waiters.pop(card_id, None)
        return row["feedback"] or ""
    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        self._review_waiters.pop(card_id, None)
        raise
    self._review_waiters.pop(card_id, None)
    row = await self._store.fetch_one(
        "SELECT feedback FROM review_cards WHERE id = ?", (card_id,)
    )
    return row["feedback"] or "" if row else ""
```

Add `self._review_waiters: dict[str, asyncio.Event] = {}` to `__init__`.

- [ ] **Step 12: Run all tests to verify everything passes**

Run: `pytest tests/test_inbox.py tests/test_brainstorm_db.py -v`
Expected: All PASS

- [ ] **Step 13: Commit**

```bash
git add src/master/db/schema.py src/master/inbox/manager.py tests/test_brainstorm_db.py tests/test_inbox.py
git commit -m "feat: brainstorm schema and InboxManager extensions"
```

---

### Task 3: Config Extensions

**Files:**
- Modify: `src/master/config.py`
- Modify: `tests/test_config.py`

**Interfaces:**
- Produces: `LayoutConfig(left_width, right_width, queue_height, stream_height)` dataclass
- Produces: `ModelConfig.researcher` field
- Produces: `MasterConfig.layout` field

- [ ] **Step 1: Write failing tests**

```python
# tests/test_config.py — append

def test_layout_config_defaults() -> None:
    from master.config import LayoutConfig
    lc = LayoutConfig()
    assert lc.left_width == "1fr"
    assert lc.right_width == "1fr"
    assert lc.queue_height == "2fr"
    assert lc.stream_height == "3fr"


def test_model_config_has_researcher() -> None:
    from master.config import ModelConfig
    mc = ModelConfig()
    assert mc.researcher is None


def test_master_config_has_layout(tmp_path: Path) -> None:
    from master.config import MasterConfig, LayoutConfig
    toml_content = (
        '[master]\n'
        '[[projects]]\n'
        'name = "app"\n'
        f'path = "{tmp_path}"\n'
    )
    toml_path = tmp_path / "master.toml"
    toml_path.write_text(toml_content)
    config = MasterConfig.load(toml_path)
    assert isinstance(config.layout, LayoutConfig)
    assert config.layout.left_width == "1fr"


def test_master_config_loads_layout_from_toml(tmp_path: Path) -> None:
    from master.config import MasterConfig
    toml_content = (
        '[master]\n'
        '[[projects]]\n'
        'name = "app"\n'
        f'path = "{tmp_path}"\n'
        '[layout]\n'
        'left_width = "2fr"\n'
        'right_width = "3fr"\n'
    )
    toml_path = tmp_path / "master.toml"
    toml_path.write_text(toml_content)
    config = MasterConfig.load(toml_path)
    assert config.layout.left_width == "2fr"
    assert config.layout.right_width == "3fr"


def test_master_config_loads_researcher_model(tmp_path: Path) -> None:
    from master.config import MasterConfig
    toml_content = (
        '[master]\n'
        '[[projects]]\n'
        'name = "app"\n'
        f'path = "{tmp_path}"\n'
        '[models]\n'
        'researcher = "claude-sonnet-5"\n'
    )
    toml_path = tmp_path / "master.toml"
    toml_path.write_text(toml_content)
    config = MasterConfig.load(toml_path)
    assert config.models.researcher == "claude-sonnet-5"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_config.py::test_layout_config_defaults -v`
Expected: FAIL — `ImportError: cannot import name 'LayoutConfig'`

- [ ] **Step 3: Implement config changes in `src/master/config.py`**

Add `LayoutConfig` dataclass:

```python
@dataclass(frozen=True, slots=True)
class LayoutConfig:
    left_width: str = "1fr"
    right_width: str = "1fr"
    queue_height: str = "2fr"
    stream_height: str = "3fr"
```

Add `researcher` to `ModelConfig`:

```python
@dataclass(frozen=True, slots=True)
class ModelConfig:
    router: str | None = None
    manager: str | None = None
    planner: str | None = None
    worker: str | None = None
    reviewer: str | None = None
    integrator: str | None = None
    researcher: str | None = None
```

Add `layout` to `MasterConfig`:

```python
layout: LayoutConfig = field(default_factory=LayoutConfig)
```

Update `MasterConfig.load()` to parse `[layout]` section:

```python
layout_row = raw.get("layout", {})
layout = LayoutConfig(
    left_width=str(layout_row.get("left_width", "1fr")),
    right_width=str(layout_row.get("right_width", "1fr")),
    queue_height=str(layout_row.get("queue_height", "2fr")),
    stream_height=str(layout_row.get("stream_height", "3fr")),
)
```

Update `ModelConfig` parsing to include `researcher`:

```python
models = ModelConfig(
    router=model_row.get("router"),
    manager=model_row.get("manager"),
    planner=model_row.get("planner"),
    worker=model_row.get("worker"),
    reviewer=model_row.get("reviewer"),
    integrator=model_row.get("integrator"),
    researcher=model_row.get("researcher"),
)
```

Pass `layout=layout` to the `cls(...)` constructor.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_config.py -v`
Expected: All PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/config.py tests/test_config.py
git commit -m "feat: add LayoutConfig and researcher model config"
```

---

### Task 4: Event Types and Stream Rendering

**Files:**
- Modify: `src/master/events/types.py`
- Modify: `src/master/ui/renderer.py`
- Modify: `tests/test_events.py`
- Modify: `tests/test_stream_renderer.py`

**Interfaces:**
- Consumes: `EventType` enum from `events/types.py`
- Produces: 12 new `EventType` values under Brainstorm category
- Produces: `StreamRenderer.render()` handling for brainstorm events

- [ ] **Step 1: Write failing tests for event types**

```python
# tests/test_events.py — append

def test_brainstorm_event_types_exist() -> None:
    from master.events.types import EventType
    expected = {
        "brainstorm_started", "brainstorm_research_started",
        "brainstorm_research_complete", "brainstorm_round_presented",
        "brainstorm_round_answered", "brainstorm_design_presented",
        "brainstorm_design_approved", "brainstorm_design_revised",
        "brainstorm_spec_written", "brainstorm_spec_approved",
        "brainstorm_completed", "brainstorm_cancelled",
    }
    actual = {e.value for e in EventType}
    assert expected.issubset(actual)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_events.py::test_brainstorm_event_types_exist -v`
Expected: FAIL — missing values

- [ ] **Step 3: Add event types to `src/master/events/types.py`**

Add after the Hygiene section:

```python
    # Brainstorm
    BRAINSTORM_STARTED = "brainstorm_started"
    BRAINSTORM_RESEARCH_STARTED = "brainstorm_research_started"
    BRAINSTORM_RESEARCH_COMPLETE = "brainstorm_research_complete"
    BRAINSTORM_ROUND_PRESENTED = "brainstorm_round_presented"
    BRAINSTORM_ROUND_ANSWERED = "brainstorm_round_answered"
    BRAINSTORM_DESIGN_PRESENTED = "brainstorm_design_presented"
    BRAINSTORM_DESIGN_APPROVED = "brainstorm_design_approved"
    BRAINSTORM_DESIGN_REVISED = "brainstorm_design_revised"
    BRAINSTORM_SPEC_WRITTEN = "brainstorm_spec_written"
    BRAINSTORM_SPEC_APPROVED = "brainstorm_spec_approved"
    BRAINSTORM_COMPLETED = "brainstorm_completed"
    BRAINSTORM_CANCELLED = "brainstorm_cancelled"
```

- [ ] **Step 4: Run event type tests to verify they pass**

Run: `pytest tests/test_events.py -v`
Expected: All PASS

- [ ] **Step 5: Write failing test for stream rendering**

Read `src/master/ui/renderer.py` first to understand the render method's signature and pattern, then write:

```python
# tests/test_stream_renderer.py — append

def test_brainstorm_started_renders() -> None:
    from master.ui.renderer import StreamRenderer
    from master.events.types import EventRecord, EventType
    renderer = StreamRenderer()
    record = EventRecord(
        id=1, timestamp="2026-01-01", type=EventType.BRAINSTORM_STARTED,
        task_id=None, worker_id=None, project="myapp",
        data={"topic": "caching", "session_id": "bs-1"},
    )
    result = renderer.render(record)
    assert result is not None
    assert "caching" in result


def test_brainstorm_research_complete_renders() -> None:
    from master.ui.renderer import StreamRenderer
    from master.events.types import EventRecord, EventType
    renderer = StreamRenderer()
    record = EventRecord(
        id=2, timestamp="2026-01-01", type=EventType.BRAINSTORM_RESEARCH_COMPLETE,
        task_id=None, worker_id=None, project="myapp",
        data={"session_id": "bs-1", "round": 1},
    )
    result = renderer.render(record)
    assert result is not None


def test_brainstorm_completed_renders() -> None:
    from master.ui.renderer import StreamRenderer
    from master.events.types import EventRecord, EventType
    renderer = StreamRenderer()
    record = EventRecord(
        id=3, timestamp="2026-01-01", type=EventType.BRAINSTORM_COMPLETED,
        task_id=None, worker_id=None, project="myapp",
        data={"topic": "caching", "spec_path": "data/plans/caching.md"},
    )
    result = renderer.render(record)
    assert result is not None
    assert "caching" in result
```

- [ ] **Step 6: Run tests to verify they fail**

Run: `pytest tests/test_stream_renderer.py::test_brainstorm_started_renders -v`
Expected: FAIL — unknown event type returns `None`

- [ ] **Step 7: Add brainstorm event rendering to `src/master/ui/renderer.py`**

Read the file to understand the existing pattern (likely a dict or match statement mapping EventType to format strings), then add entries for all brainstorm events. Use a `●` prefix with cyan style for brainstorm events. Example entries:

```python
EventType.BRAINSTORM_STARTED: lambda r: f"● [{r.project}] brainstorming: {r.data.get('topic', '?')}",
EventType.BRAINSTORM_RESEARCH_STARTED: lambda r: f"  ▸ [{r.project}] researching...",
EventType.BRAINSTORM_RESEARCH_COMPLETE: lambda r: f"  ▸ [{r.project}] research complete (round {r.data.get('round', '?')})",
EventType.BRAINSTORM_ROUND_PRESENTED: lambda r: f"  ▸ [{r.project}] questions ready (round {r.data.get('round', '?')})",
EventType.BRAINSTORM_ROUND_ANSWERED: lambda r: f"  ▸ [{r.project}] answers received (round {r.data.get('round', '?')})",
EventType.BRAINSTORM_DESIGN_PRESENTED: lambda r: f"  ▸ [{r.project}] design section: {r.data.get('section', '?')}",
EventType.BRAINSTORM_DESIGN_APPROVED: lambda r: f"  ✓ [{r.project}] section approved: {r.data.get('section', '?')}",
EventType.BRAINSTORM_DESIGN_REVISED: lambda r: f"  ↻ [{r.project}] section revised: {r.data.get('section', '?')}",
EventType.BRAINSTORM_SPEC_WRITTEN: lambda r: f"  ▸ [{r.project}] spec drafted",
EventType.BRAINSTORM_SPEC_APPROVED: lambda r: f"  ✓ [{r.project}] spec approved: {r.data.get('spec_path', '?')}",
EventType.BRAINSTORM_COMPLETED: lambda r: f"● [{r.project}] brainstorm complete: {r.data.get('topic', '?')}",
EventType.BRAINSTORM_CANCELLED: lambda r: f"● [{r.project}] brainstorm cancelled: {r.data.get('topic', '?')}",
```

- [ ] **Step 8: Run all renderer tests to verify they pass**

Run: `pytest tests/test_stream_renderer.py tests/test_events.py -v`
Expected: All PASS

- [ ] **Step 9: Commit**

```bash
git add src/master/events/types.py src/master/ui/renderer.py tests/test_events.py tests/test_stream_renderer.py
git commit -m "feat: brainstorm event types and stream rendering"
```

---

### Task 5: Router Extension

**Files:**
- Modify: `src/master/roles/master.py`
- Modify: `src/master/core/entities.py`
- Modify: `tests/test_master_role.py`

**Interfaces:**
- Consumes: `RouteAction.BRAINSTORM` from Task 1
- Produces: `RouteResult.topic` field (default `""`)
- Produces: `MasterRouter.route()` returning `BRAINSTORM` actions with `project` and `topic`
- Produces: Updated LLM classification prompt including brainstorm action

- [ ] **Step 1: Write failing tests**

```python
# tests/test_master_role.py — append

@pytest.mark.asyncio
async def test_route_brainstorm_action(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """LLM can classify input as brainstorming."""
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "brainstorm", "project": "myapp", "topic": "caching strategy",
         "summary": "brainstorm caching strategy"},
    ]}))
    items = await router.route("let's think about how caching should work")
    assert len(items) == 1
    assert items[0].action == RouteAction.BRAINSTORM
    assert items[0].project == "myapp"
    assert items[0].topic == "caching strategy"


@pytest.mark.asyncio
async def test_route_brainstorm_emits_event(
    router: MasterRouter, mock_pool: SessionPool, bus: EventBus,
) -> None:
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "brainstorm", "project": "myapp", "topic": "auth redesign",
         "summary": "brainstorm auth redesign"},
    ]}))
    await router.route("brainstorm the auth redesign")
    routed = await bus.query(types=[EventType.INPUT_ROUTED])
    assert len(routed) >= 1


@pytest.mark.asyncio
async def test_route_brainstorm_prompt_includes_brainstorm_option(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    """The LLM prompt must describe the brainstorm action."""
    await router.route("do something vague")
    prompt = mock_pool.send.call_args.args[1]
    assert "brainstorm" in prompt.lower()


@pytest.mark.asyncio
async def test_route_brainstorm_mixed_with_task(
    router: MasterRouter, mock_pool: SessionPool,
) -> None:
    mock_pool.send = AsyncMock(return_value=json.dumps({"items": [
        {"action": "brainstorm", "project": "myapp", "topic": "caching",
         "summary": "brainstorm caching"},
        {"action": "task", "project": "backend", "kind": "bug",
         "summary": "fix crash"},
    ]}))
    items = await router.route("think about caching and fix the crash")
    assert len(items) == 2
    assert items[0].action == RouteAction.BRAINSTORM
    assert items[1].action == RouteAction.TASK
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_master_role.py::test_route_brainstorm_action -v`
Expected: FAIL — `RouteResult` has no `topic` field / `_parse_item` doesn't handle brainstorm

- [ ] **Step 3: Add `topic` to `RouteResult` in `src/master/core/entities.py`**

```python
@dataclass(frozen=True, slots=True)
class RouteResult:
    project: str
    action: RouteAction = RouteAction.TASK
    task_id: str | None = None
    kind: TaskKind = TaskKind.FEATURE
    summary: str = ""
    answer: str = ""
    question: str = ""
    feedback_message: str = ""
    topic: str = ""
```

- [ ] **Step 4: Update `_parse_item` in `src/master/roles/master.py`**

Add brainstorm handling after the feedback block:

```python
if action == RouteAction.BRAINSTORM:
    raw_project = data.get("project", "")
    canonical = self._resolve_project(raw_project)
    if not canonical:
        return RouteResult(
            project="",
            action=RouteAction.CLARIFY,
            question=f"Which project for brainstorming: {data.get('topic', original_text)}",
            summary=original_text,
        )
    return RouteResult(
        project=canonical,
        action=RouteAction.BRAINSTORM,
        topic=data.get("topic", data.get("summary", original_text)),
        summary=data.get("summary", original_text),
    )
```

- [ ] **Step 5: Update the LLM classification prompt**

Add brainstorm as an option in `_llm_classify`:

```python
"- Brainstorm: {\"action\": \"brainstorm\", \"project\": \"<name>\","
" \"topic\": \"<short topic slug>\","
" \"summary\": \"<concise description>\"}\n"
```

Add to the instructions:

```python
"If the input asks to brainstorm, design, think through, or explore\n"
" how something should work, return a brainstorm item.\n"
```

- [ ] **Step 6: Update route() to emit events for brainstorm actions**

In the `route` method, after handling `FEEDBACK`, add:

```python
elif item.action == RouteAction.BRAINSTORM:
    await self._bus.emit(
        EventType.INPUT_ROUTED,
        project=item.project,
        data={"summary": item.summary, "topic": item.topic, "method": "llm"},
    )
```

- [ ] **Step 7: Run tests to verify they pass**

Run: `pytest tests/test_master_role.py -v`
Expected: All PASS

- [ ] **Step 8: Commit**

```bash
git add src/master/core/entities.py src/master/roles/master.py tests/test_master_role.py
git commit -m "feat: route brainstorm actions"
```

---

### Task 6: BrainstormRunner and BrainstormPool

**Files:**
- Create: `src/master/harness/brainstorm.py`
- Create: `tests/test_brainstorm_runner.py`

**Interfaces:**
- Consumes: `BrainstormSession`, `BrainstormRound`, `BrainstormStatus`, `VALID_BRAINSTORM_TRANSITIONS` from Task 1
- Consumes: `InboxManager.create_card`, `wait_for_answer`, `create_review_card`, `wait_for_review`, `submit_review` from Task 2
- Consumes: `Store`, `EventBus`, `SessionPool` from existing code
- Consumes: brainstorm event types from Task 4
- Produces: `BrainstormRunner(session, project, inbox, store, bus, pool, learnings)` — drives one session
- Produces: `BrainstormRunner.run() -> Path` — returns spec path
- Produces: `BrainstormPool.start(project, topic) -> BrainstormSession`
- Produces: `BrainstormPool.cancel(session_id) -> None`
- Produces: `BrainstormPool.active(project=None) -> list[BrainstormSession]`
- Produces: `BrainstormPool.get(session_id) -> BrainstormSession | None`

- [ ] **Step 1: Write failing tests for BrainstormRunner**

```python
# tests/test_brainstorm_runner.py

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from master.core.enums import BrainstormStatus, Role
from master.core.entities import BrainstormSession, Question, Answer
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.sessions.pool import SessionPool
from master.core.entities import Session
from master.config import ProjectConfig


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    yield s
    await s.close()


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def mock_pool() -> SessionPool:
    pool = MagicMock(spec=SessionPool)
    fake_session = Session(id="s-r1", role="researcher")
    pool.acquire = AsyncMock(return_value=fake_session)
    pool.release = AsyncMock()
    pool.send = AsyncMock()
    return pool


@pytest.fixture
def project(tmp_path: Path) -> ProjectConfig:
    p = tmp_path / "myapp"
    p.mkdir(exist_ok=True)
    return ProjectConfig(name="myapp", path=p)


@pytest.fixture
def session() -> BrainstormSession:
    return BrainstormSession(
        session_id="bs-1", project="myapp",
        topic="caching", status=BrainstormStatus.RESEARCHING,
    )


async def test_runner_creates_session_in_db(
    store, bus, inbox, mock_pool, project, session, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormRunner

    # LLM returns done immediately
    mock_pool.send = AsyncMock(return_value=json.dumps({
        "context": "Already designed",
        "questions": [],
        "phase": "done",
        "spec": "# Caching\nUse LRU.",
    }))

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    spec_path = await runner.run()
    assert spec_path.exists()
    assert "Caching" in spec_path.read_text()


async def test_runner_questioning_round(
    store, bus, inbox, mock_pool, project, session, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormRunner

    call_count = 0

    async def mock_send(session_id, prompt, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "Found 3 cache patterns in the codebase.",
                "questions": [{
                    "text": "Which pattern?",
                    "options": ["LRU", "Write-through"],
                    "descriptions": ["Fast reads", "Consistent writes"],
                    "recommended": 0,
                }],
                "phase": "questioning",
            })
        else:
            return json.dumps({
                "context": "Design complete.",
                "questions": [],
                "phase": "done",
                "spec": "# Caching\nUse LRU per user choice.",
            })

    mock_pool.send = AsyncMock(side_effect=mock_send)

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data",
    )

    # Answer the question asynchronously
    async def answer_question():
        await asyncio.sleep(0.1)
        cards = await inbox.pending()
        while not cards:
            await asyncio.sleep(0.05)
            cards = await inbox.pending()
        card = cards[0]
        await inbox.answer(card.id, [Answer(question_index=0, selected_option=0)])

    asyncio.create_task(answer_question())
    spec_path = await runner.run()
    assert spec_path.exists()
    assert call_count == 2


async def test_runner_emits_brainstorm_events(
    store, bus, inbox, mock_pool, project, session, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormRunner

    mock_pool.send = AsyncMock(return_value=json.dumps({
        "context": "", "questions": [], "phase": "done",
        "spec": "# Spec",
    }))

    events = []
    async def capture(ev):
        events.append(ev)
    bus.subscribe(capture)

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    await runner.run()

    event_types = {e.type for e in events}
    assert EventType.BRAINSTORM_STARTED in event_types
    assert EventType.BRAINSTORM_COMPLETED in event_types


async def test_runner_stores_rounds_in_db(
    store, bus, inbox, mock_pool, project, session, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormRunner

    call_count = 0
    async def mock_send(session_id, prompt, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "Found patterns.",
                "questions": [{"text": "Q?", "options": ["A", "B"],
                              "descriptions": [], "recommended": 0}],
                "phase": "questioning",
            })
        return json.dumps({
            "context": "", "questions": [], "phase": "done",
            "spec": "# Spec",
        })

    mock_pool.send = AsyncMock(side_effect=mock_send)

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data",
    )

    async def answer():
        await asyncio.sleep(0.1)
        cards = await inbox.pending()
        while not cards:
            await asyncio.sleep(0.05)
            cards = await inbox.pending()
        await inbox.answer(cards[0].id, [Answer(question_index=0, selected_option=0)])

    asyncio.create_task(answer())
    await runner.run()

    rounds = await store.fetch_all(
        "SELECT * FROM brainstorm_rounds WHERE session_id = ?", ("bs-1",)
    )
    assert len(rounds) >= 1
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_brainstorm_runner.py::test_runner_creates_session_in_db -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'master.harness.brainstorm'`

- [ ] **Step 3: Implement BrainstormRunner**

Create `src/master/harness/brainstorm.py`:

```python
from __future__ import annotations

import json
import logging
from pathlib import Path
from uuid import uuid4

from master.config import ProjectConfig
from master.core.enums import BrainstormStatus, Role, VALID_BRAINSTORM_TRANSITIONS
from master.core.entities import (
    Answer, BrainstormRound, BrainstormSession, Question,
)
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.sessions.pool import SessionPool

logger = logging.getLogger(__name__)


class BrainstormRunner:
    def __init__(
        self,
        session: BrainstormSession,
        project: ProjectConfig,
        inbox: InboxManager,
        store: Store,
        bus: EventBus,
        pool: SessionPool,
        data_dir: Path,
        model: str | None = None,
    ) -> None:
        self._session = session
        self._project = project
        self._inbox = inbox
        self._store = store
        self._bus = bus
        self._pool = pool
        self._data_dir = data_dir
        self._model = model
        self._opencode_session_id: str | None = None
        self._round_number = 0

    async def run(self) -> Path:
        await self._persist_session()
        await self._bus.emit(
            EventType.BRAINSTORM_STARTED,
            project=self._session.project,
            data={"topic": self._session.topic, "session_id": self._session.session_id},
        )

        oc_session = await self._pool.acquire(
            Role.RESEARCHER, model=self._model,
        )
        self._opencode_session_id = oc_session.id

        try:
            spec_content = await self._round_loop()
            spec_path = await self._write_spec(spec_content)
            await self._set_status(BrainstormStatus.DONE)
            await self._bus.emit(
                EventType.BRAINSTORM_COMPLETED,
                project=self._session.project,
                data={
                    "topic": self._session.topic,
                    "spec_path": str(spec_path),
                    "session_id": self._session.session_id,
                },
            )
            return spec_path
        finally:
            if self._opencode_session_id:
                await self._pool.release(self._opencode_session_id)

    async def _round_loop(self) -> str:
        accumulated_answers: list[str] = []

        while True:
            self._round_number += 1
            await self._set_status(BrainstormStatus.RESEARCHING)
            await self._bus.emit(
                EventType.BRAINSTORM_RESEARCH_STARTED,
                project=self._session.project,
                data={"session_id": self._session.session_id, "round": self._round_number},
            )

            prompt = self._build_prompt(accumulated_answers)
            response = await self._pool.send(self._opencode_session_id, prompt)

            await self._bus.emit(
                EventType.BRAINSTORM_RESEARCH_COMPLETE,
                project=self._session.project,
                data={"session_id": self._session.session_id, "round": self._round_number},
            )

            try:
                data = json.loads(response)
            except json.JSONDecodeError:
                data = {"context": response, "questions": [], "phase": "done", "spec": response}

            phase = data.get("phase", "done")

            if phase == "done":
                return data.get("spec", data.get("context", ""))

            # Store round
            questions = [
                Question(
                    text=q["text"],
                    options=tuple(q.get("options", ())),
                    descriptions=tuple(q.get("descriptions", ())),
                    recommended=q.get("recommended", -1),
                    multi_select=q.get("multi_select", False),
                )
                for q in data.get("questions", [])
            ]

            round_entity = BrainstormRound(
                round_id=uuid4().hex[:12],
                session_id=self._session.session_id,
                round_number=self._round_number,
                context=data.get("context", ""),
                questions=tuple(questions),
            )
            await self._persist_round(round_entity)

            # Present to user
            await self._set_status(BrainstormStatus.WAITING)
            # Use a dummy task_id for inbox FK — brainstorm cards use session_id
            card_id = await self._inbox.create_card(
                task_id=self._session.session_id,
                questions=questions,
                context=data.get("context", ""),
                source_type="brainstorm",
                session_id=self._session.session_id,
            )

            await self._bus.emit(
                EventType.BRAINSTORM_ROUND_PRESENTED,
                project=self._session.project,
                data={"session_id": self._session.session_id, "round": self._round_number},
            )

            answers = await self._inbox.wait_for_answer(card_id)

            await self._bus.emit(
                EventType.BRAINSTORM_ROUND_ANSWERED,
                project=self._session.project,
                data={"session_id": self._session.session_id, "round": self._round_number},
            )

            # Format answers for next prompt
            answer_parts = []
            for a in answers:
                q = questions[a.question_index] if a.question_index < len(questions) else None
                if q and a.selected_option is not None and a.selected_option < len(q.options):
                    opt_text = q.options[a.selected_option]
                    part = f"Q: {q.text} → {opt_text}"
                else:
                    part = f"Q{a.question_index}: option {a.selected_option}"
                if a.clarification:
                    part += f" (note: {a.clarification})"
                answer_parts.append(part)
            accumulated_answers.append("\n".join(answer_parts))

    def _build_prompt(self, previous_answers: list[str]) -> str:
        parts = [
            f"Project: {self._project.name}",
            f"Project path: {self._project.path}",
            f"Topic: {self._session.topic}",
            f"Round: {self._round_number}",
        ]
        if previous_answers:
            parts.append("\nPrevious answers:")
            for i, ans in enumerate(previous_answers, 1):
                parts.append(f"Round {i}: {ans}")
        parts.append(
            "\nResearch the codebase and return JSON:\n"
            '{"context": "research findings as rich text", '
            '"questions": [{"text": "...", "options": ["A", "B"], '
            '"descriptions": ["desc A", "desc B"], "recommended": 0, '
            '"multi_select": false}], '
            '"phase": "questioning" | "designing" | "done", '
            '"spec": "full spec markdown (only when phase=done)"}'
        )
        return "\n".join(parts)

    async def _write_spec(self, content: str) -> Path:
        plans_dir = self._data_dir / "plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        spec_path = plans_dir / f"{self._session.topic}.md"
        spec_path.write_text(content, encoding="utf-8")
        return spec_path

    async def _persist_session(self) -> None:
        await self._store.execute(
            "INSERT OR REPLACE INTO brainstorm_sessions (id, project, topic, status) "
            "VALUES (?, ?, ?, ?)",
            (self._session.session_id, self._session.project,
             self._session.topic, self._session.status.value),
        )

    async def _persist_round(self, round: BrainstormRound) -> None:
        from master.inbox.manager import _questions_to_json
        await self._store.execute(
            "INSERT INTO brainstorm_rounds (id, session_id, round_number, context, questions) "
            "VALUES (?, ?, ?, ?, ?)",
            (round.round_id, round.session_id, round.round_number,
             round.context, _questions_to_json(list(round.questions))),
        )

    async def _set_status(self, status: BrainstormStatus) -> None:
        current = self._session.status
        allowed = VALID_BRAINSTORM_TRANSITIONS.get(current, set())
        if status not in allowed and status != current:
            logger.warning("invalid brainstorm transition: %s → %s", current, status)
            return
        object.__setattr__(self._session, "status", status)
        await self._store.execute(
            "UPDATE brainstorm_sessions SET status = ?, "
            "updated_at = strftime('%Y-%m-%dT%H:%M:%f', 'now') WHERE id = ?",
            (status.value, self._session.session_id),
        )
```

Note: The inbox FK constraint requires a task_id in the inbox table. For brainstorm cards, we use the session_id as the task_id. This requires either:
1. Relaxing the FK constraint (remove `REFERENCES tasks(id)` from inbox table), OR
2. Inserting a dummy task row for the brainstorm session

Choose option 1 — remove the FK from the inbox table in migration 3. Add to `_MIGRATIONS[3]`:
This can't be done with ALTER TABLE in SQLite. Instead, the initial CREATE TABLE already uses `REFERENCES tasks(id)`, but SQLite doesn't enforce FKs unless `PRAGMA foreign_keys=ON`. Since we set that pragma, we need a workaround.

Best approach: add a new column `source_id TEXT` to inbox that is NOT FK-constrained, and use it instead of `task_id` for brainstorm cards. OR simpler: insert a placeholder in the tasks table for brainstorm sessions.

Simplest: in `BrainstormRunner._round_loop`, before creating the inbox card, insert a placeholder task row if needed:

```python
await self._store.execute(
    "INSERT OR IGNORE INTO tasks (id, project, status, kind, summary) "
    "VALUES (?, ?, 'planning', 'investigation', ?)",
    (self._session.session_id, self._session.project, f"brainstorm: {self._session.topic}"),
)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_brainstorm_runner.py -v`
Expected: All PASS

- [ ] **Step 5: Write failing tests for BrainstormPool**

```python
# tests/test_brainstorm_runner.py — append

async def test_pool_start_creates_session(store, bus, inbox, mock_pool, project, tmp_path) -> None:
    from master.harness.brainstorm import BrainstormPool

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox, session_pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    session = await pool.start(project, "caching")
    assert session.project == "myapp"
    assert session.topic == "caching"
    assert session.status == BrainstormStatus.RESEARCHING


async def test_pool_active_returns_sessions(store, bus, inbox, mock_pool, project, tmp_path) -> None:
    from master.harness.brainstorm import BrainstormPool

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox, session_pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    await pool.start(project, "caching")
    await pool.start(project, "auth")
    active = pool.active()
    assert len(active) == 2


async def test_pool_active_filters_by_project(store, bus, inbox, mock_pool, project, tmp_path) -> None:
    from master.harness.brainstorm import BrainstormPool

    other_project = ProjectConfig(name="other", path=tmp_path / "other")
    (tmp_path / "other").mkdir()

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox, session_pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    await pool.start(project, "caching")
    await pool.start(other_project, "logging")

    myapp_sessions = pool.active(project="myapp")
    assert len(myapp_sessions) == 1
    assert myapp_sessions[0].topic == "caching"


async def test_pool_cancel(store, bus, inbox, mock_pool, project, tmp_path) -> None:
    from master.harness.brainstorm import BrainstormPool

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox, session_pool=mock_pool,
        data_dir=tmp_path / "data",
    )
    session = await pool.start(project, "caching")
    await pool.cancel(session.session_id)
    assert len(pool.active()) == 0
```

- [ ] **Step 6: Run tests to verify they fail**

Run: `pytest tests/test_brainstorm_runner.py::test_pool_start_creates_session -v`
Expected: FAIL — `ImportError: cannot import name 'BrainstormPool'`

- [ ] **Step 7: Implement BrainstormPool**

Add to `src/master/harness/brainstorm.py`:

```python
class BrainstormPool:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        inbox: InboxManager,
        session_pool: SessionPool,
        data_dir: Path,
    ) -> None:
        self._store = store
        self._bus = bus
        self._inbox = inbox
        self._session_pool = session_pool
        self._data_dir = data_dir
        self._sessions: dict[str, BrainstormSession] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    async def start(
        self, project: ProjectConfig, topic: str, model: str | None = None,
    ) -> BrainstormSession:
        session = BrainstormSession(
            session_id=uuid4().hex[:12],
            project=project.name,
            topic=topic,
            status=BrainstormStatus.RESEARCHING,
        )
        self._sessions[session.session_id] = session

        runner = BrainstormRunner(
            session=session, project=project, inbox=self._inbox,
            store=self._store, bus=self._bus, pool=self._session_pool,
            data_dir=self._data_dir, model=model,
        )
        task = asyncio.create_task(
            runner.run(), name=f"brainstorm:{session.session_id}",
        )
        self._tasks[session.session_id] = task
        task.add_done_callback(lambda t: self._on_done(session.session_id, t))
        return session

    async def cancel(self, session_id: str) -> None:
        task = self._tasks.pop(session_id, None)
        if task and not task.done():
            task.cancel()
        self._sessions.pop(session_id, None)
        await self._store.execute(
            "UPDATE brainstorm_sessions SET status = ? WHERE id = ?",
            (BrainstormStatus.CANCELLED.value, session_id),
        )
        await self._bus.emit(
            EventType.BRAINSTORM_CANCELLED,
            data={"session_id": session_id},
        )

    def active(self, project: str | None = None) -> list[BrainstormSession]:
        sessions = list(self._sessions.values())
        if project:
            sessions = [s for s in sessions if s.project == project]
        return sessions

    def get(self, session_id: str) -> BrainstormSession | None:
        return self._sessions.get(session_id)

    def _on_done(self, session_id: str, task: asyncio.Task) -> None:
        self._sessions.pop(session_id, None)
        self._tasks.pop(session_id, None)
```

Add `import asyncio` to the imports.

- [ ] **Step 8: Run all brainstorm runner tests**

Run: `pytest tests/test_brainstorm_runner.py -v`
Expected: All PASS

- [ ] **Step 9: Commit**

```bash
git add src/master/harness/brainstorm.py tests/test_brainstorm_runner.py
git commit -m "feat: BrainstormRunner and BrainstormPool"
```

---

### Task 7: MasterApp Integration

**Files:**
- Modify: `src/master/app.py`
- Modify: `tests/test_app_new.py`

**Interfaces:**
- Consumes: `BrainstormPool.start`, `cancel`, `active` from Task 6
- Consumes: `RouteAction.BRAINSTORM` from Task 1
- Consumes: `MasterConfig.models.researcher` from Task 3
- Produces: `MasterApp._handle_input` handles `BRAINSTORM` route actions
- Produces: `/brainstorm` slash command
- Produces: Queue display includes brainstorm sessions

- [ ] **Step 1: Write failing tests**

```python
# tests/test_app_new.py — append (or create test_app_brainstorm.py)

# Read test_app_new.py first to understand the test patterns used there,
# then write tests following the same fixture and mock patterns.

async def test_handle_brainstorm_route_starts_session(app_with_mocks) -> None:
    """BRAINSTORM route creates a brainstorm session."""
    app = app_with_mocks  # fixture that sets up MasterApp with mocked deps
    # Mock router to return BRAINSTORM action
    from master.core.entities import RouteResult
    from master.core.enums import RouteAction
    app._router.route = AsyncMock(return_value=[
        RouteResult(project="myapp", action=RouteAction.BRAINSTORM,
                    topic="caching", summary="brainstorm caching"),
    ])
    await app._handle_input("let's brainstorm caching")
    # Verify brainstorm pool was called
    assert app._brainstorm_pool.start.called or len(app._brainstorm_pool.active()) > 0


async def test_brainstorm_command_lists_sessions(app_with_mocks) -> None:
    """'/brainstorm' lists active brainstorm sessions."""
    app = app_with_mocks
    await app._handle_command("/brainstorm")
    # Should not error, should add event to TUI
```

Note: the exact fixture shape depends on test_app_new.py patterns. Read that file and match.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_app_new.py -k brainstorm -v` (or the new test file)
Expected: FAIL — `MasterApp` has no `_brainstorm_pool`

- [ ] **Step 3: Implement in `src/master/app.py`**

Add import:

```python
from master.harness.brainstorm import BrainstormPool
```

Add to `__init__`:

```python
self._brainstorm_pool: BrainstormPool | None = None
```

Add to `start()` after `self._inbox` setup:

```python
self._brainstorm_pool = BrainstormPool(
    store=self._store, bus=self._bus, inbox=self._inbox,
    session_pool=self._pool, data_dir=self._config.data_dir,
)
```

Add brainstorm handling in `_handle_input`, after the `FEEDBACK` block:

```python
if route.action == RouteAction.BRAINSTORM:
    project_cfg = self._find_project(route.project)
    if project_cfg and self._brainstorm_pool:
        await self._brainstorm_pool.start(
            project_cfg, route.topic,
            model=self._config.models.researcher,
        )
    continue
```

Add `/brainstorm` command handling in `_handle_command`:

```python
if cmd == "/brainstorm":
    parts = command.split()
    if len(parts) >= 3 and parts[1] == "cancel":
        session_id = parts[2]
        if self._brainstorm_pool:
            await self._brainstorm_pool.cancel(session_id)
            if self._tui:
                self._tui.add_event(None, f"cancelled brainstorm {session_id}")
    elif self._brainstorm_pool:
        sessions = self._brainstorm_pool.active()
        if not sessions:
            if self._tui:
                self._tui.add_event(None, "no active brainstorm sessions")
        else:
            for s in sessions:
                if self._tui:
                    self._tui.add_event(None, f"● {s.project}:{s.topic} ({s.status.value})")
    return
```

Add brainstorm sessions to `_refresh_task_queue`:

After the existing task queue rendering, add brainstorm sessions:

```python
if self._brainstorm_pool:
    bs_sessions = self._brainstorm_pool.active()
    if bs_sessions:
        lines.append(Text())
        lines.append(Text("▸ brainstorming"))
        for s in bs_sessions:
            style = "cyan" if s.status == BrainstormStatus.RESEARCHING else "yellow"
            line = Text(f"  ● {s.project}:{s.topic} ({s.status.value})", style=style, no_wrap=True)
            lines.append(line)
```

Add `BrainstormStatus` import.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_app_new.py -v`
Expected: All PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/app.py tests/test_app_new.py
git commit -m "feat: integrate brainstorming into MasterApp"
```

---

### Task 8: InputsPanel Widget

**Files:**
- Create: `src/master/ui/inputs_panel.py`
- Create: `tests/test_inputs_panel.py`
- Modify: `src/master/ui/app.py`

**Interfaces:**
- Consumes: `CompoundCard` with `context`, `source_type`, `session_id` from Task 1
- Consumes: `ReviewCard` from Task 1
- Consumes: `LayoutConfig` from Task 3
- Produces: `InputsPanel` widget — replaces `InboxPanel`
- Produces: Rich-rendered cards with descriptions, recommended highlights
- Produces: Card stacking (collapsed on top, active expanded at bottom)
- Produces: `Shift+↑/↓` card cycling, `↑/↓` option navigation, `Space` select, `Enter` submit
- Produces: Notes field as last row, "Other" with inline typing

- [ ] **Step 1: Write failing tests for InputsPanel**

```python
# tests/test_inputs_panel.py

from __future__ import annotations

import pytest

from master.core.entities import Answer, CompoundCard, Question, ReviewCard
from master.core.enums import InboxStatus


def _make_question_card(card_id: str = "c1", task_id: str = "t1") -> CompoundCard:
    return CompoundCard(
        id=card_id, task_id=task_id,
        questions=(
            Question(
                text="Cache strategy?",
                options=("LRU", "Write-through", "Other"),
                descriptions=("Fast reads, stale risk", "Consistent writes", ""),
                recommended=0,
            ),
        ),
        context="Research found 3 cache patterns in the codebase.",
        source_type="brainstorm",
        session_id="bs-1",
    )


def _make_review_card(card_id: str = "rc1") -> ReviewCard:
    return ReviewCard(
        id=card_id, session_id="bs-1",
        section_title="Data Flow",
        content="Cache entries are created at the service layer on read-miss.",
    )


def test_inputs_panel_imports() -> None:
    from master.ui.inputs_panel import InputsPanel
    assert InputsPanel is not None


def test_inputs_panel_set_cards_shows_widget() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card = _make_question_card()
    panel.set_question_cards([card])
    assert panel.has_class("has-cards")


def test_inputs_panel_empty_hides() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([])
    assert not panel.has_class("has-cards")


def test_inputs_panel_active_card_is_last() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card1 = _make_question_card("c1", "t1")
    card2 = _make_question_card("c2", "t2")
    panel.set_question_cards([card1, card2])
    assert panel.active_card is not None
    assert panel.active_card.id == "c2"


def test_inputs_panel_navigate_card_changes_active() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    card1 = _make_question_card("c1", "t1")
    card2 = _make_question_card("c2", "t2")
    panel.set_question_cards([card1, card2])
    panel.navigate_card(-1)
    assert panel.active_card.id == "c1"


def test_inputs_panel_select_option() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([_make_question_card()])
    panel.select_option(1)  # move to second option
    answers = panel.get_answers()
    assert answers[0].selected_option == 1


def test_inputs_panel_toggle_multiselect() -> None:
    from master.ui.inputs_panel import InputsPanel
    multi_card = CompoundCard(
        id="mc1", task_id="t1",
        questions=(
            Question(
                text="Select features",
                options=("Auth", "Cache", "Logging"),
                descriptions=("", "", ""),
                recommended=0,
                multi_select=True,
            ),
        ),
    )
    panel = InputsPanel()
    panel.set_question_cards([multi_card])
    panel.toggle_option()  # toggle first option
    panel.select_option(1)  # move to second
    panel.toggle_option()  # toggle second
    answers = panel.get_answers()
    assert set(answers[0].selected_options) == {0, 1}


def test_inputs_panel_render_includes_descriptions() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([_make_question_card()])
    rendered = panel.render_active_card()
    assert "Fast reads, stale risk" in rendered
    assert "Consistent writes" in rendered


def test_inputs_panel_render_includes_context() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([_make_question_card()])
    rendered = panel.render_active_card()
    assert "Research found 3 cache patterns" in rendered


def test_inputs_panel_render_highlights_recommended() -> None:
    from master.ui.inputs_panel import InputsPanel
    panel = InputsPanel()
    panel.set_question_cards([_make_question_card()])
    rendered = panel.render_active_card()
    assert "(rec)" in rendered or "recommended" in rendered.lower()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_inputs_panel.py::test_inputs_panel_imports -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: Implement InputsPanel**

Create `src/master/ui/inputs_panel.py`. Key behaviors:

- Extends `Widget`, `can_focus = True`
- Manages a list of `CompoundCard` and optionally `ReviewCard`
- Active card is the LAST in the list (bottom of panel)
- `navigate_card(delta)` — `Shift+↑/↓`, changes active index
- `select_option(delta)` — `↑/↓`, changes selected option within active card
- `toggle_option()` — `Space`, toggles selection
- `get_answers()` — returns current answers
- `submit_answers()` — posts `AnswerSubmitted` message
- `render_active_card()` — returns rich text string with context, questions, descriptions, recommended marker
- Collapsed cards render as single lines at the top
- Rich markup: descriptions dim, recommended bold, selected marked with ●/☑

The widget should use `Static` children for the collapsed-cards area and the active-card area, updating their content via `update()`.

Implementation is ~200 lines. Follow the same patterns as the existing `InboxPanel` but with Rich markup instead of plain text.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_inputs_panel.py -v`
Expected: All PASS

- [ ] **Step 5: Write failing test for TUI layout change**

```python
# tests/test_tui_new.py — append or create test_tui_layout.py

async def test_tui_has_inputs_panel() -> None:
    from master.ui.app import MasterTUI
    app = MasterTUI()
    async with app.run_test():
        panel = app.query_one("#inputs", expect_type=None)
        assert panel is not None


async def test_tui_has_three_regions() -> None:
    from master.ui.app import MasterTUI
    app = MasterTUI()
    async with app.run_test():
        assert app.query_one("#queue-pane") is not None
        assert app.query_one("#stream-pane") is not None
        assert app.query_one("#inputs-pane") is not None
```

- [ ] **Step 6: Run tests to verify they fail**

Run: `pytest tests/test_tui_new.py -k inputs -v` (or the new file)
Expected: FAIL — no `#inputs` element

- [ ] **Step 7: Update `src/master/ui/app.py` layout**

Replace the compose method to use the new 50/50 layout:

```python
def compose(self) -> ComposeResult:
    with Horizontal(id="workspace"):
        with Vertical(id="left-pane"):
            with Vertical(id="queue-pane"):
                yield Static("QUEUE — All", id="queue-heading", classes="section-heading")
                yield RichLog(id="task-queues", wrap=False, highlight=False, markup=False)
            with Vertical(id="stream-pane"):
                yield Static("STREAM", classes="section-heading")
                yield StreamPanel(id="stream")
            yield InputPanel(
                id="task-input",
                placeholder="Give master a task...",
            )
        with Vertical(id="inputs-pane"):
            yield Static("INPUTS", classes="section-heading")
            yield InputsPanel(id="inputs")
```

Update CSS to reflect the new layout:

```python
CSS = """
Screen { background: $background; }
#workspace { height: 1fr; background: $background; }
#left-pane {
    width: 1fr;
    background: $background;
    border-right: solid $primary-muted;
    padding: 0 1 1 1;
}
#queue-pane { height: 2fr; }
#stream-pane { height: 3fr; }
#inputs-pane {
    width: 1fr;
    background: $background;
    padding: 0 1 1 1;
}
/* ... existing styles for StreamPanel, task-queues, etc ... */
"""
```

Update imports: replace `InboxPanel` with `InputsPanel`.

Update event handlers: replace `InboxPanel.AnswerSubmitted` with `InputsPanel.AnswerSubmitted`.

Update `set_inbox_cards` to call `InputsPanel.set_question_cards`.

Update `action_toggle_inbox_focus` to target `#inputs` instead of `#inbox`.

- [ ] **Step 8: Run TUI tests to verify they pass**

Run: `pytest tests/test_tui_new.py -v`
Expected: All PASS

- [ ] **Step 9: Run full test suite**

Run: `pytest -v`
Expected: All PASS. Fix any tests that reference the old `InboxPanel` or old layout.

- [ ] **Step 10: Commit**

```bash
git add src/master/ui/inputs_panel.py src/master/ui/app.py tests/test_inputs_panel.py tests/test_tui_new.py
git commit -m "feat: InputsPanel widget and new 50/50 TUI layout"
```

---

### Task 9: Researcher System Prompt

**Files:**
- Create: `src/master/roles/researcher.py`
- Create: `tests/test_researcher.py`

**Interfaces:**
- Consumes: `LearningExtractor.active_for_prompt(project, Role.RESEARCHER)` from existing code
- Produces: `build_researcher_prompt(project, project_path, topic, round_number, previous_answers, learnings)` — returns the system prompt string

- [ ] **Step 1: Write failing tests**

```python
# tests/test_researcher.py

from __future__ import annotations


def test_build_researcher_prompt_includes_project() -> None:
    from master.roles.researcher import build_researcher_prompt
    prompt = build_researcher_prompt(
        project="myapp", project_path="/path/to/myapp",
        topic="caching", round_number=1,
    )
    assert "myapp" in prompt
    assert "caching" in prompt


def test_build_researcher_prompt_includes_learnings() -> None:
    from master.roles.researcher import build_researcher_prompt
    prompt = build_researcher_prompt(
        project="myapp", project_path="/path",
        topic="caching", round_number=1,
        learnings="- Prefers LRU\n- Wants TTL on all entries",
    )
    assert "Prefers LRU" in prompt
    assert "TTL" in prompt


def test_build_researcher_prompt_includes_previous_answers() -> None:
    from master.roles.researcher import build_researcher_prompt
    prompt = build_researcher_prompt(
        project="myapp", project_path="/path",
        topic="caching", round_number=2,
        previous_answers=["Round 1: Q: Cache strategy? → LRU"],
    )
    assert "LRU" in prompt
    assert "Round 1" in prompt


def test_build_researcher_prompt_requires_json_output() -> None:
    from master.roles.researcher import build_researcher_prompt
    prompt = build_researcher_prompt(
        project="myapp", project_path="/path",
        topic="caching", round_number=1,
    )
    assert "json" in prompt.lower()
    assert "context" in prompt
    assert "questions" in prompt
    assert "phase" in prompt
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_researcher.py -v`
Expected: FAIL — `ModuleNotFoundError`

- [ ] **Step 3: Implement `src/master/roles/researcher.py`**

```python
from __future__ import annotations


def build_researcher_prompt(
    project: str,
    project_path: str,
    topic: str,
    round_number: int,
    previous_answers: list[str] | None = None,
    learnings: str = "",
) -> str:
    parts = [
        f"You are a design researcher for the {project} project.",
        f"Project path: {project_path}",
        f"Topic: {topic}",
        f"Round: {round_number}",
        "",
        "Your job is to research the codebase thoroughly, then ask structured",
        "questions to help the user make design decisions. Be opinionated —",
        "always include a recommended option with rationale.",
        "",
        "Rules:",
        "- Research the codebase BEFORE formulating questions",
        "- Every option MUST have a description explaining the trade-off",
        "- Mark one option as recommended with reasoning",
        "- Apply YAGNI — don't suggest features the user didn't ask for",
        "- Ask only questions that materially affect the design",
        "- When you have enough information, transition to phase 'done'",
        "",
    ]

    if learnings:
        parts.extend(["## Learned Preferences", learnings, ""])

    if previous_answers:
        parts.append("## Previous Answers")
        for ans in previous_answers:
            parts.append(ans)
        parts.append("")

    parts.extend([
        "Return ONLY valid JSON in this format:",
        '{',
        '  "context": "your research findings as rich text",',
        '  "questions": [',
        '    {',
        '      "text": "the question",',
        '      "options": ["Option A", "Option B"],',
        '      "descriptions": ["why A", "why B"],',
        '      "recommended": 0,',
        '      "multi_select": false',
        '    }',
        '  ],',
        '  "phase": "questioning",',
        '  "spec": ""',
        '}',
        '',
        'phase must be one of:',
        '- "questioning": you have questions for the user',
        '- "designing": you are presenting design sections for review',
        '- "done": design is complete, spec field contains the full spec markdown',
    ])

    return "\n".join(parts)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_researcher.py -v`
Expected: All PASS

- [ ] **Step 5: Update BrainstormRunner to use the researcher prompt**

In `src/master/harness/brainstorm.py`, update `_build_prompt` to call `build_researcher_prompt` instead of inline string building. Import from `master.roles.researcher`.

- [ ] **Step 6: Run all brainstorm tests to verify nothing broke**

Run: `pytest tests/test_brainstorm_runner.py tests/test_researcher.py -v`
Expected: All PASS

- [ ] **Step 7: Commit**

```bash
git add src/master/roles/researcher.py tests/test_researcher.py src/master/harness/brainstorm.py
git commit -m "feat: researcher system prompt"
```

---

### Task 10: Preference Recording for Brainstorm Choices

**Files:**
- Modify: `src/master/harness/brainstorm.py`
- Create: `tests/test_brainstorm_preferences.py`

**Interfaces:**
- Consumes: `ExperienceRecorder.record(experience)` from existing code
- Consumes: `LearningExtractor.active_for_prompt(project, Role.RESEARCHER)` from existing code
- Produces: Brainstorm answer choices recorded as `Experience` entities with `category="brainstorm_choice"`
- Produces: Learnings injected into researcher prompt on subsequent rounds

- [ ] **Step 1: Write failing tests**

```python
# tests/test_brainstorm_preferences.py

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.core.enums import BrainstormStatus, Role
from master.core.entities import Answer, BrainstormSession, Experience, Session
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.inbox.manager import InboxManager
from master.intelligence.experiences import ExperienceRecorder
from master.sessions.pool import SessionPool
from master.config import ProjectConfig


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    yield s
    await s.close()


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def experiences(store: Store, bus: EventBus) -> ExperienceRecorder:
    return ExperienceRecorder(store, bus)


async def test_brainstorm_records_experience_on_answer(
    store, bus, inbox, experiences, tmp_path,
) -> None:
    from master.harness.brainstorm import BrainstormRunner

    mock_pool = MagicMock(spec=SessionPool)
    mock_pool.acquire = AsyncMock(return_value=Session(id="s-1", role="researcher"))
    mock_pool.release = AsyncMock()

    call_count = 0
    async def mock_send(session_id, prompt, **kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "Found patterns.",
                "questions": [{"text": "Strategy?", "options": ["LRU", "LFU"],
                              "descriptions": ["fast", "accurate"], "recommended": 0}],
                "phase": "questioning",
            })
        return json.dumps({"context": "", "questions": [], "phase": "done", "spec": "# Spec"})

    mock_pool.send = AsyncMock(side_effect=mock_send)

    session = BrainstormSession(
        session_id="bs-pref", project="myapp", topic="caching",
        status=BrainstormStatus.RESEARCHING,
    )
    project = ProjectConfig(name="myapp", path=tmp_path)

    runner = BrainstormRunner(
        session=session, project=project, inbox=inbox,
        store=store, bus=bus, pool=mock_pool,
        data_dir=tmp_path / "data", experiences=experiences,
    )

    async def answer():
        await asyncio.sleep(0.1)
        cards = await inbox.pending()
        while not cards:
            await asyncio.sleep(0.05)
            cards = await inbox.pending()
        await inbox.answer(cards[0].id, [Answer(question_index=0, selected_option=0)])

    asyncio.create_task(answer())
    await runner.run()

    rows = await store.fetch_all(
        "SELECT * FROM experiences WHERE category = ?", ("brainstorm_choice",)
    )
    assert len(rows) >= 1
    assert "LRU" in rows[0]["content"]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_brainstorm_preferences.py -v`
Expected: FAIL — `BrainstormRunner.__init__` doesn't accept `experiences`

- [ ] **Step 3: Add experience recording to BrainstormRunner**

In `src/master/harness/brainstorm.py`:

Add `experiences: ExperienceRecorder | None = None` to `__init__`.

After answers are received in `_round_loop`, record each choice:

```python
if self._experiences:
    for a in answers:
        q = questions[a.question_index] if a.question_index < len(questions) else None
        if q and a.selected_option is not None and a.selected_option < len(q.options):
            content = (
                f"Q: {q.text}\n"
                f"Chose: {q.options[a.selected_option]}\n"
                f"Over: {', '.join(opt for i, opt in enumerate(q.options) if i != a.selected_option)}"
            )
            if a.clarification:
                content += f"\nNote: {a.clarification}"
            experience = Experience(
                id=uuid4().hex[:12],
                project=self._session.project,
                role=Role.RESEARCHER.value,
                category="brainstorm_choice",
                content=content,
            )
            await self._experiences.record(experience)
```

Import `Experience` and `Role`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_brainstorm_preferences.py -v`
Expected: All PASS

- [ ] **Step 5: Commit**

```bash
git add src/master/harness/brainstorm.py tests/test_brainstorm_preferences.py
git commit -m "feat: record brainstorm choices as experiences"
```

---

### Task 11: Full Integration Test

**Files:**
- Create: `tests/test_brainstorm_integration.py`

**Interfaces:**
- Consumes: All previous tasks
- Produces: End-to-end test that verifies the complete brainstorm flow with mocked LLM

- [ ] **Step 1: Write the integration test**

```python
# tests/test_brainstorm_integration.py

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.config import MasterConfig, ProjectConfig, ModelConfig, LayoutConfig
from master.core.entities import Answer, Session
from master.core.enums import BrainstormStatus, RouteAction
from master.db.store import Store
from master.db.schema import initialize
from master.events.bus import EventBus
from master.events.types import EventType
from master.inbox.manager import InboxManager
from master.harness.brainstorm import BrainstormRunner, BrainstormPool
from master.sessions.pool import SessionPool


@pytest.fixture
async def store(tmp_path: Path):
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    yield s
    await s.close()


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def inbox(store: Store, bus: EventBus) -> InboxManager:
    return InboxManager(store, bus)


@pytest.fixture
def mock_pool() -> SessionPool:
    pool = MagicMock(spec=SessionPool)
    pool.acquire = AsyncMock(return_value=Session(id="s-1", role="researcher"))
    pool.release = AsyncMock()
    return pool


@pytest.fixture
def project(tmp_path: Path) -> ProjectConfig:
    p = tmp_path / "myapp"
    p.mkdir(exist_ok=True)
    return ProjectConfig(name="myapp", path=p)


async def test_full_brainstorm_flow(
    store, bus, inbox, mock_pool, project, tmp_path,
) -> None:
    """Complete flow: 2 question rounds → spec → done."""
    call_count = 0

    async def mock_send(session_id, prompt, **kw):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return json.dumps({
                "context": "The codebase has no caching. The data layer uses direct DB queries.",
                "questions": [
                    {"text": "Cache strategy?", "options": ["LRU", "Write-through"],
                     "descriptions": ["Fast reads", "Consistent"], "recommended": 0},
                    {"text": "Cache location?", "options": ["Service", "Repository"],
                     "descriptions": ["Near business logic", "Transparent"],
                     "recommended": 0},
                ],
                "phase": "questioning",
            })
        elif call_count == 2:
            return json.dumps({
                "context": "Based on LRU + service layer choice, TTL-based invalidation fits best.",
                "questions": [
                    {"text": "TTL duration?", "options": ["5min", "15min", "1hr"],
                     "descriptions": ["Fresh", "Balanced", "Stale risk"],
                     "recommended": 1},
                ],
                "phase": "questioning",
            })
        else:
            return json.dumps({
                "context": "Design complete.",
                "questions": [],
                "phase": "done",
                "spec": "# Caching Design\n\n## Strategy\nLRU with 15min TTL at service layer.\n",
            })

    mock_pool.send = AsyncMock(side_effect=mock_send)

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox,
        session_pool=mock_pool, data_dir=tmp_path / "data",
    )
    session = await pool.start(project, "caching")
    assert session.status == BrainstormStatus.RESEARCHING

    # Answer round 1
    async def answer_round(expected_q_count: int, selections: list[int]):
        cards = await inbox.pending()
        while not cards:
            await asyncio.sleep(0.05)
            cards = await inbox.pending()
        card = cards[-1]
        assert len(card.questions) == expected_q_count
        answers = [Answer(question_index=i, selected_option=s) for i, s in enumerate(selections)]
        await inbox.answer(card.id, answers)

    # Wait for round 1 to appear, then answer
    await asyncio.sleep(0.2)
    await answer_round(2, [0, 0])

    # Wait for round 2 to appear, then answer
    await asyncio.sleep(0.2)
    await answer_round(1, [1])

    # Wait for completion
    await asyncio.sleep(0.5)

    # Verify spec was written
    spec_path = tmp_path / "data" / "plans" / "caching.md"
    assert spec_path.exists()
    content = spec_path.read_text()
    assert "LRU" in content
    assert "15min" in content

    # Verify rounds were persisted
    rounds = await store.fetch_all(
        "SELECT * FROM brainstorm_rounds ORDER BY round_number"
    )
    assert len(rounds) >= 2

    # Verify events were emitted
    events = await bus.query(types=[EventType.BRAINSTORM_STARTED])
    assert len(events) >= 1
    completed = await bus.query(types=[EventType.BRAINSTORM_COMPLETED])
    assert len(completed) >= 1


async def test_brainstorm_cancel(
    store, bus, inbox, mock_pool, project, tmp_path,
) -> None:
    """Cancelling a brainstorm session stops it."""
    # LLM hangs (never responds) to simulate long research
    mock_pool.send = AsyncMock(side_effect=asyncio.CancelledError)

    pool = BrainstormPool(
        store=store, bus=bus, inbox=inbox,
        session_pool=mock_pool, data_dir=tmp_path / "data",
    )
    session = await pool.start(project, "caching")
    await asyncio.sleep(0.1)
    await pool.cancel(session.session_id)

    assert len(pool.active()) == 0
    row = await store.fetch_one(
        "SELECT status FROM brainstorm_sessions WHERE id = ?",
        (session.session_id,),
    )
    assert row["status"] == "cancelled"
```

- [ ] **Step 2: Run tests to verify they pass**

Run: `pytest tests/test_brainstorm_integration.py -v`
Expected: All PASS (these test the assembled system from previous tasks)

- [ ] **Step 3: Run full test suite**

Run: `pytest -v`
Expected: All tests PASS. Fix any regressions.

- [ ] **Step 4: Commit**

```bash
git add tests/test_brainstorm_integration.py
git commit -m "test: brainstorm integration tests"
```

---

## File Map

| File | Responsibility |
|------|---------------|
| `src/master/core/enums.py` | `BrainstormStatus`, `VALID_BRAINSTORM_TRANSITIONS`, `RouteAction.BRAINSTORM`, `Role.RESEARCHER` |
| `src/master/core/entities.py` | `BrainstormSession`, `BrainstormRound`, `ReviewCard`, `Question.descriptions`, `CompoundCard.context/source_type/session_id`, `RouteResult.topic` |
| `src/master/db/schema.py` | `brainstorm_sessions`, `brainstorm_rounds`, `review_cards` tables, migration v3 |
| `src/master/inbox/manager.py` | Extended `create_card`, `create_review_card`, `submit_review`, `wait_for_review`, fixed serialization |
| `src/master/config.py` | `LayoutConfig`, `ModelConfig.researcher` |
| `src/master/events/types.py` | 12 brainstorm event types |
| `src/master/ui/renderer.py` | Brainstorm event rendering |
| `src/master/roles/master.py` | `BRAINSTORM` route handling, updated LLM prompt |
| `src/master/roles/researcher.py` | `build_researcher_prompt()` |
| `src/master/harness/brainstorm.py` | `BrainstormRunner`, `BrainstormPool` |
| `src/master/ui/inputs_panel.py` | `InputsPanel` widget |
| `src/master/ui/app.py` | New 50/50 layout, `InputsPanel` integration |
| `src/master/app.py` | `BRAINSTORM` routing, `/brainstorm` command, `BrainstormPool` lifecycle |
