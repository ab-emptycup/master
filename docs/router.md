# Router

The Master router converts natural-language input into direct answers or validated orchestration
actions. It uses an LLM for interpretation while Python retains authority over execution.

## Session Model

The router uses a persistent `SessionHandle` containing:

- a dedicated `opencode serve` process bound to `127.0.0.1` on an available TCP port;
- an HTTP client for that process;
- one OpenCode conversation `session_id`;
- locks that prevent prompts from interleaving.

The conversation preserves context across requests. Every request also includes a fresh runtime
snapshot so decisions do not rely solely on conversation memory.

## Routing Flow

1. Python records the input and builds a snapshot of projects, tasks, and pending questions.
2. The router acquires its lock and restores or starts the Master session.
3. It sends the input, source, unique ID, snapshot, and open pending candidates.
4. OpenCode requires a response matching the `MasterDecision` JSON schema.
5. Python validates references and route semantics against the snapshot.
6. A repairable failure gets one retry with a refreshed snapshot.
7. The accepted decision and its pending effects are persisted.
8. Python validates live targets again and dispatches each effect.

The calls are asynchronous, so other application work continues while the LLM responds. Routing
itself is serialized: another routing request waits for the current request to release the lock.

## Decision Contract

A decision contains one of these shapes:

| Shape | Meaning |
| --- | --- |
| Answer | Respond without taking action |
| Routes | Apply one or more actions |
| Answer and routes | Respond and apply actions |
| Clarification | Ask a question and wait for more input |

Clarification cannot be combined with an answer or routes.

## Route Types

| Route | Effect |
| --- | --- |
| `task` | Persist and schedule new project work |
| `feedback` | Add guidance to an active task |
| `pending_input_answer` | Resolve an exact open question |
| `project_message` | Forward a message to a project manager |
| `meta` | Record an orchestrator-level preference |
| `control` | Request confirmation for a control command |
| `no_action` | Ignore non-actionable voice input |

## Validation

OpenCode first enforces the JSON schema, including required fields, types, limits, and enums. Python
then checks behavior that a schema cannot express:

- confidence is sufficient for an answer or action;
- clarification is not mixed with other output;
- projects and aliases resolve to configured projects;
- task and pending IDs refer to current valid targets;
- each route contains its required fields;
- control and `no_action` routes are used only in allowed contexts;
- duplicate or excessive routes are rejected.

Invalid structured output receives OpenCode's schema retries. A semantic routing error receives one
complete repair attempt. If validation still fails, no route is applied.

## Clarifications

The LLM returns a clarification when it cannot safely choose an answer or route. Low-confidence
actions are rejected unless the LLM returns a clarification instead.

Python stores a single pending clarification containing the request, question, input source, and
expiry. The next input is routed with this context:

```text
Pending request: ...
Pending question: ...
User reply: ...
```

A further clarification retains the accumulated context. A successful answer or route clears it.
The reply has its own input ID; the pending clarification does not directly store the original input
ID.

## Reliability

Decisions are persisted before dispatch. Each route has a stable effect ID and tracked state, so
restart recovery can determine whether an interrupted action was applied, remains pending, or is
uncertain. Live targets are checked immediately before dispatch to catch state changes that occurred
while the LLM was responding.

## Future Direction

Input ingestion should acknowledge and persist user input immediately, then queue routing
independently. This keeps interaction responsive while preserving route ordering, clarification
context, and idempotent effects.
