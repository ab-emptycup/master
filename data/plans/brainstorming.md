# Brainstorming in Master

Adds brainstorming as a first-class workflow in Master. A brainstorming session is a
multi-round research→question→answer cycle that produces a design spec, which then
feeds into the existing planner→worker pipeline.

## Goals

- Brainstorm inside the TUI without switching to another tool or losing Master context
- Multiple brainstorming sessions can run in parallel alongside normal tasks
- Research happens proactively before presenting questions
- Preference learning makes sessions faster over time
- Seamless transition: brainstorm → spec → planner → workers

## Non-Goals

- Replacing the existing task pipeline
- Freeform chat (every round has structured output)
- Real-time collaborative brainstorming (single user)

---

## Data Model

### BrainstormSession

New entity, not a task subtype. Stored in SQLite.

```
session_id: str (UUID)
project: str
topic: str (short slug, e.g. "caching", "auth-redesign")
status: BrainstormStatus
created_at: float
updated_at: float
```

**BrainstormStatus** enum: `RESEARCHING`, `WAITING`, `DRAFTING`, `REVIEW`, `DONE`, `CANCELLED`

- `RESEARCHING` — OpenCode session exploring codebase
- `WAITING` — card presented, waiting for user input
- `DRAFTING` — LLM writing the spec
- `REVIEW` — spec presented for user approval
- `DONE` — spec approved, ready to become a task
- `CANCELLED` — user cancelled

### BrainstormRound

One research→question→answer cycle. Stored in SQLite.

```
round_id: str (UUID)
session_id: str (FK)
round_number: int
context: str (research findings, rich text)
questions_json: str (serialized list of Question)
answers_json: str (serialized list of Answer, null until answered)
created_at: float
answered_at: float | None
```

### Extended Question Model

The existing `Question` entity needs a `descriptions` field for option descriptions:

```python
@dataclass(frozen=True, slots=True)
class Question:
    text: str
    options: tuple[str, ...]
    descriptions: tuple[str, ...] = ()   # NEW: one per option, can be empty strings
    recommended: int = -1
    multi_select: bool = False
    followups: dict[int, tuple[str, ...]] = field(default_factory=dict)
```

### Extended Answer Model

The existing `Answer` entity needs reliable multi-select and notes support:

```python
@dataclass(frozen=True, slots=True)
class Answer:
    question_index: int
    selected_option: int | None = None
    selected_options: tuple[int, ...] = ()
    clarification: str = ""   # notes / freeform "other" text
```

Fix: `selected_options` must be serialized in `_answers_to_json` (currently missing).

### Card Types

Both types use the same queue and panel. They differ in layout and input format.

**QuestionCard** — the existing CompoundCard, extended:
- `context: str` preamble (research findings shown above questions)
- `source_type: "brainstorm" | "task"` to distinguish origin
- `session_id: str | None` for brainstorm cards

**ReviewCard** — new card type for design section and spec review:
- `content: str` — the design prose to review
- `section_title: str` — heading for the section
- `source_type: "brainstorm"`
- `session_id: str`
- No questions — has a freeform feedback input instead
- Empty feedback + Enter = approve. Text + Enter = request changes.

Both extend a base `InputCard` that carries: `id`, `task_id | session_id`, `source_type`,
`status`, `created_at`.

---

## Routing

### New RouteAction

Add `BRAINSTORM` to `RouteAction` enum.

### Router Prompt Update

The master router's LLM classification prompt adds `BRAINSTORM` as an action. The
prompt instructs the LLM to classify as brainstorm when the user wants to explore,
design, think through, or brainstorm a feature — as opposed to requesting execution.

Examples:
- "let's think about how caching should work" → `BRAINSTORM`
- "brainstorm the auth redesign for eagle" → `BRAINSTORM`
- "how should we handle error recovery?" → `BRAINSTORM`
- "add caching to the query layer" → `TASK`
- "what's the status of the auth work?" → `ANSWER`

The route item includes `project` (required) and `topic` (extracted from input).

---

## Brainstorm Engine

### Module: `src/master/harness/brainstorm.py`

**BrainstormRunner** — manages one brainstorming session's lifecycle.

```python
class BrainstormRunner:
    def __init__(self, session: BrainstormSession, project: ProjectConfig,
                 inbox: InboxManager, store: Store, bus: EventBus,
                 sessions: SessionPool, learnings: LearningExtractor): ...

    async def run(self) -> Path:
        """Run the brainstorm loop. Returns path to the written spec."""
```

### Round Loop

```
1. Compose system prompt (project context + learned preferences)
2. Send to OpenCode session: "Research and produce round 1"
3. Session uses its tools to explore the codebase
4. Session returns structured JSON:
   {
     "context": "research findings as rich text",
     "questions": [
       {"text": "...", "options": ["A", "B"], "descriptions": ["...", "..."],
        "recommended": 0, "multi_select": false}
     ],
     "phase": "questioning" | "designing" | "done"
   }
5. If phase == "questioning":
   - Create QuestionCard with context + questions
   - Post to inbox → card appears in Inputs panel
   - Wait for user answers (no timeout — brainstorming is async)
   - Feed answers back to session with preference context
   - Record choices for preference learning
   - Go to step 2 for next round
6. If phase == "designing":
   - Session returns design sections one at a time
   - Each section → ReviewCard in Inputs panel
   - User approves or gives feedback per section
   - Feedback fed back to session, section regenerated
   - Continue until all sections approved
7. If phase == "done":
   - Session writes complete spec
   - Final ReviewCard with full spec for approval
   - On approval: save to data/plans/<topic>.md, transition to DONE
```

### Role: RESEARCHER

New `Role.RESEARCHER` in the Role enum. System prompt:

- Receives: project path, project config, file tree summary, recent learnings
- Instructed to: research thoroughly before asking, produce structured JSON,
  include descriptions for every option, mark recommended options, apply YAGNI,
  ask only questions that affect the design
- Output format: always the structured JSON above, never freeform prose
- Knows when to transition from questioning to designing to done

### ModelConfig Addition

Add `researcher` to `ModelConfig` for model override:

```python
@dataclass(frozen=True, slots=True)
class ModelConfig:
    router: str = ""
    manager: str = ""
    planner: str = ""
    worker: str = ""
    reviewer: str = ""
    integrator: str = ""
    researcher: str = ""   # NEW
```

### Session Management

**BrainstormPool** — manages active sessions across projects.

```python
class BrainstormPool:
    async def start(self, project: str, topic: str) -> BrainstormSession: ...
    async def cancel(self, session_id: str) -> None: ...
    def active(self, project: str = None) -> list[BrainstormSession]: ...
    def get(self, session_id: str) -> BrainstormSession | None: ...
```

Multiple sessions per project allowed. Sessions persist across Master restarts
(status + rounds in SQLite, OpenCode session reconnected or restarted with context
replay from stored rounds).

### Commands

- `/brainstorm [project]` — list active sessions, or start a new one
- `/brainstorm cancel <session_id>` — cancel a session

---

## Inputs Panel (TUI)

### Layout

The current 2-panel layout (stream-pane 3fr | queue-pane 2fr) changes to a
3-region layout: left column (50%) and right column (50%).

Left column contains queue (top 40%) and stream (bottom 60%) and input box.
Right column is the Inputs panel.

```
┌───────────────────┬───────────────────────────┐
│ QUEUE (40%)       │ INPUTS                    │
│  ● brainstorm     │                           │
│    eagle:cache    │ [master:auth] OAuth or..  │
│  ■ task fix #42   │                           │
├───────────────────┤ ┌─ [eagle:ui] Round 3 ──┐ │
│ STREAM (60%)      │ │ Research found the     │ │
│  ▸ researching    │ │ component tree...      │ │
│  ▸ found 3 ptns   │ │                        │ │
│  ▸ worker ✓       │ │ Where should state?    │ │
│                   │ │  ● A) Context (rec)   │ │
├───────────────────┤ │  ○ B) URL params      │ │
│ > input           │ │  [notes: _________]   │ │
│                   │ └────────────────────────┘ │
└───────────────────┴───────────────────────────┘
       50%                     50%
```

**Stability:** The layout is always this shape. The Inputs panel is always present —
empty when no requests are pending. No panels appear or disappear.

**Configurability:** Panel sizes are configurable in `master.toml` under a new
`[layout]` section. The layout arrangement itself is also configurable for future
experimentation:

```toml
[layout]
left_width = "1fr"
right_width = "1fr"
queue_height = "2fr"
stream_height = "3fr"
```

### Inputs Panel Widget

Replaces the current `InboxPanel`. New widget: `InputsPanel`.

**Structure:**
- Header: `INPUTS`
- Body: stacked cards — collapsed cards on top, active card expanded at bottom
- All pending input requests from any source (brainstorm rounds, task clarifications,
  planner questions) appear here

**Card stacking:**
- Pending cards shown as single-line summaries at the top
- Active card (the one user is currently answering) is expanded at the bottom
- Format of collapsed cards: `[project:topic] question summary text...`

**Navigation:**
- `Tab` — focus the Inputs panel (from input box or stream)
- `Shift+↑/↓` — cycle which card is active (shift a different card to the expanded
  bottom position, collapse the current one)
- `↑/↓` — navigate within the active card (options, notes field, "Other")
- `Space` — select an option (toggle for multi-select)
- `Enter` — submit the card
- `Escape` — return focus to input box

**QuestionCard interaction:**
- Arrow keys move between options. Notes field is the last "row" below options.
- "Other" is the last option. When selected (via space or arrow-key focus), typing
  is enabled inline — no separate hotkey needed.
- Notes field: arrow down past the last option lands on it, start typing.
- Space selects/deselects options. Enter submits all answers.

**ReviewCard interaction:**
- Content is displayed as scrollable rich text.
- Feedback text input at the bottom.
- Arrow keys scroll the content.
- Focus starts on the feedback input.
- Enter with empty feedback = approve.
- Enter with text = submit feedback (request changes).

### Rendering

Cards must render with Rich markup (not plain text as current InboxPanel does).
- Option descriptions in a dimmer style below the option label
- Recommended option highlighted (bold or colored)
- Selected option marked with filled circle/checkbox
- Context/research text in normal style
- Section dividers between context and questions

---

## Preference Learning

Extends the existing `LearningExtractor` infrastructure.

### What Gets Tracked

After each answered round, the brainstorm runner records an `Experience`:
- `category: "brainstorm_choice"`
- `content`: the question text + chosen option + context summary
- `project`, `role: RESEARCHER`

The existing `LearningExtractor.periodic_sweep()` picks these up and extracts
patterns when it finds similar choices across sessions.

### How Preferences Feed Back

- `LearningExtractor.active_for_prompt(project, Role.RESEARCHER)` returns
  confirmed brainstorming preferences
- Injected into the researcher's system prompt as `## Learned Preferences`
- The researcher LLM uses these to shift recommended answers and skip
  questions the user always answers the same way
- Auto-answered questions include a note: "Applied your usual preference
  for X — override below if needed"

### Storage

Same as existing learnings: `learnings` table in SQLite, confirmed/rejected flow.
Human-readable export to `data/preferences/<project>/researcher.md` for review.

---

## Spec Output & Transition to Tasks

### Spec Generation

When all design sections are approved:
1. Researcher session composes the full spec from approved sections
2. Spec saved to `data/plans/<topic>.md`
3. Final ReviewCard presented with the complete spec
4. User approves or requests changes

### Transition

On spec approval:
1. BrainstormSession status → `DONE`
2. Master creates a Task with `kind=FEATURE` (or as classified)
3. Task description includes the spec path and a summary
4. Research context from the brainstorm session is passed to the planner
   as supplementary context for better task decomposition
5. Normal planner→worker pipeline takes over

The brainstorm's accumulated research context (codebase findings, user decisions,
preference rationale) is formatted and injected into the planner's initial prompt
so it doesn't re-research what the brainstorm already covered.

---

## Event Types

New events under a `Brainstorm` category:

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

These feed into the stream panel via the existing `StreamRenderer`.

---

## Config Changes

### master.toml additions

```toml
[layout]
left_width = "1fr"      # left column width
right_width = "1fr"     # right column (Inputs panel) width
queue_height = "2fr"    # queue section height within left column
stream_height = "3fr"   # stream section height within left column

[models]
researcher = ""         # model override for brainstorm sessions
```

### LayoutConfig

New frozen dataclass:

```python
@dataclass(frozen=True, slots=True)
class LayoutConfig:
    left_width: str = "1fr"
    right_width: str = "1fr"
    queue_height: str = "2fr"
    stream_height: str = "3fr"
```

Added to `MasterConfig` as `layout: LayoutConfig`.

---

## Files Changed

| File | Change |
|------|--------|
| `src/master/core/enums.py` | Add `BrainstormStatus`, `RouteAction.BRAINSTORM`, `Role.RESEARCHER` |
| `src/master/core/entities.py` | Add `descriptions` to `Question`, fix `selected_options` serialization, add `BrainstormSession`, `BrainstormRound`, `InputCard`, `ReviewCard` |
| `src/master/harness/brainstorm.py` | New: `BrainstormRunner`, `BrainstormPool` |
| `src/master/roles/master.py` | Update router prompt for `BRAINSTORM` action |
| `src/master/roles/researcher.py` | New: researcher system prompt and JSON schema |
| `src/master/inbox/manager.py` | Support `ReviewCard`, no-timeout wait, card source types |
| `src/master/ui/inputs_panel.py` | New: replaces `InboxPanel` — rich rendering, card stacking, Shift+↑/↓ navigation, notes field, "Other" inline typing |
| `src/master/ui/app.py` | New layout: 50/50 columns, queue/stream left, Inputs right. Use `LayoutConfig` for sizes. |
| `src/master/app.py` | Handle `BRAINSTORM` route, manage `BrainstormPool`, `/brainstorm` command |
| `src/master/events/types.py` | Add brainstorm event types |
| `src/master/ui/renderer.py` | Render brainstorm events in stream |
| `src/master/config.py` | Add `LayoutConfig`, `researcher` to `ModelConfig` |
| `src/master/intelligence/learnings.py` | No changes needed — existing infrastructure handles new role |
| `src/master/store.py` | New tables: `brainstorm_sessions`, `brainstorm_rounds` |
