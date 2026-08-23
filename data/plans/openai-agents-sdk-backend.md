# OpenAI Agents SDK Backend

## Goal

Add the OpenAI Agents SDK as an optional backend alongside ACP. Each role selects its backend independently while retaining the current orchestration, session, isolation, approval, and task lifecycle behavior.

## Configuration

Add a `[backends]` section parallel to `[models]`:

```toml
[backends]
router = "acp"
planner = "openai-agents"
worker = "openai-agents"
manager = "acp"

[models]
router = "gpt-5.6-sol"
planner = "gpt-5.6-sol"
worker = "gpt-5.6-sol"
manager = "gpt-5.6-sol"
```

Missing role entries default to `acp`, preserving existing configurations. Reject unknown backend names during config validation. The initial SDK backend supports OpenAI models only and reads standard OpenAI credentials from the environment.

## Architecture

Introduce a backend-neutral agent interface covering session creation, prompt execution, cancellation, and cleanup. Keep the existing ACP implementation behind this interface and add an OpenAI Agents SDK implementation.

Backend selection occurs when a role session is created. Model selection remains per prompt. Routing, task ownership, worker assignment, worktrees, event storage, and user interaction remain owned by the master harness.

The SDK adapter must not introduce agent handoffs or a second orchestration hierarchy. One SDK agent corresponds to one existing master role invocation.

## Agent Execution

An SDK agent runs autonomously until it produces a final result, fails, or is cancelled. It may perform multiple local tool calls before returning. This allows planners and workers to inspect the project and complete work without the master driving each tool step.

The SDK run executes outside the manager's scheduling path so a long-running model or tool call does not block unrelated orchestration work.

## Sessions

Preserve the caller's existing session policy:

- Routing requests remain ephemeral.
- Persistent role sessions retain their current lifetime.
- Context never crosses projects, tasks, or role sessions.
- `/clear` and normal task cleanup release SDK session state.
- Cancellation propagates into the active SDK run.

The backend adapter follows session lifecycle instructions from the harness rather than choosing persistence itself.

## Tools

Expose the same local function-tool set to all SDK-backed roles. The adapters provide the local capabilities required for project inspection and modification, including file access, search, and command execution.

Every tool executes with the assigned project worktree as its working directory. Paths must remain within the boundaries enforced by the current tool policy. Tool calls use the existing approval policy; this design adds no new approval system.

Tool loops are owned by the SDK runner. The master receives only the completed result or structured failure, not intermediate tool events.

## Results And Events

Successful runs return the final agent output through the existing prompt result path. Do not add a separate SDK event stream or expose intermediate tool calls in the normal UI.

Internal SDK diagnostics may be logged for debugging, but they must not alter the user-facing stream contract or leak secrets and tool arguments.

## Failure Handling

There is no automatic retry or ACP fallback. A failed run returns a structured failure containing:

- Role and task identity
- Error category and safe message
- Whether any tool may have caused side effects
- Available partial output
- Cancellation or timeout state

The task is marked failed through the existing lifecycle. The parent receives the failure, adds task-specific context, and asks the user how to proceed. Workers do not bypass their parent to contact the user directly.

## Compatibility

ACP remains available and unchanged. Mixed deployments are supported, such as an ACP router with SDK planners and workers. Backend differences must remain behind the common interface so routing and task lifecycle code do not branch on backend type.

The first release supports only OpenAI through the official Agents SDK. OpenAI-compatible endpoints, hosted tools, SDK handoffs, automatic fallback, and role-specific tool sets are out of scope.

## Implementation Areas

- Extend `src/master/config.py` with validated per-role backend configuration.
- Extract the backend-neutral contract from the current ACP session path.
- Retain ACP behavior in `src/master/harness/acp.py` and related session code.
- Add an OpenAI Agents SDK adapter under `src/master/harness/`.
- Add local function-tool adapters that enforce cwd and current policy.
- Map SDK completion, cancellation, and failure into existing task results.

## Verification

Tests must cover:

- Existing configuration defaults every role to ACP.
- Different roles can select different backends.
- SDK runs receive the configured model and assigned worktree.
- SDK agents can make multiple tool calls before returning.
- Ephemeral and persistent sessions preserve current behavior.
- Cancellation stops an active SDK run.
- Successful runs expose only final output.
- Failures return the structured payload without retry or fallback.
- Parent escalation reaches the user with task context.
- Existing ACP and live end-to-end tests continue to pass.

## Acceptance Criteria

A project can configure an SDK-backed planner or worker while retaining an ACP-backed router or manager. The SDK agent can autonomously use local tools inside its assigned worktree and return a final result. Existing sessions and approvals behave unchanged. Failures are explicit, structured, and escalated through the parent without fallback.