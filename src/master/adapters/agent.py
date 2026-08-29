"""AgentAdapter — Claude Agent SDK with ClaudeSDKClient.

One client per adapter instance. Context carries across
explore → design → plan → execute → review.
bypassPermissions for all phases.
canUseTool bridges AskUserQuestion to inbox via ask_user().
git diff for ground-truth files_changed.
"""
from __future__ import annotations

import logging
from pathlib import Path

from master.adapters.base import (
    DesignResult,
    ImplementResult,
    ExploreResult,
    ModelAdapter,
    PlanResult,
    ReviewResult,
)
from master.core.entities import Question
from master.inbox.manager import InboxManager

logger = logging.getLogger(__name__)

FULL_TOOLS = ["Read", "Write", "Edit", "Bash", "Grep", "Glob"]


def _usage_get(usage, key: str) -> int:
    """Read a usage field. The SDK returns a dict on some versions, an object on others."""
    value = usage.get(key, 0) if isinstance(usage, dict) else getattr(usage, key, 0)
    return value if isinstance(value, int) else 0


class AgentAdapter(ModelAdapter):
    """ModelAdapter backed by the Claude Agent SDK.

    One ClaudeSDKClient per adapter instance. Context carries across
    phases. Plan mode for explore/design/plan, bypassPermissions for
    execute/review.
    """

    def __init__(
        self,
        model: str = "claude-sonnet-5",
        *,
        inbox: InboxManager | None,
        task_id: str,
    ) -> None:
        super().__init__(inbox=inbox, task_id=task_id)
        self._model = model
        self._client = None
        self._input_tokens = 0
        self._output_tokens = 0
        self._cache_read_tokens = 0
        self.on_activity = None  # optional async callback, called on each tool use

    def tokens(self) -> tuple[int, int]:
        return (self._input_tokens, self._output_tokens)

    async def _ensure_client(self, cwd: Path, permission_mode: str = "bypassPermissions"):
        """Lazily create the SDK client on first use."""
        if self._client is not None:
            return
        try:
            from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
        except ImportError as exc:
            raise RuntimeError(
                "claude-agent-sdk not installed. pip install claude-agent-sdk"
            ) from exc

        async def _pre_tool_hook(hook_input):
            if self.on_activity:
                await self.on_activity()
            if self._pending_feedback:
                context = "User feedback (apply immediately):\n" + "\n".join(
                    self._pending_feedback,
                )
                self._pending_feedback.clear()
                return {"hookEventName": "PreToolUse", "additionalContext": context}
            return {"hookEventName": "PreToolUse"}

        options = ClaudeAgentOptions(
            model=self._model,
            cwd=str(cwd),
            permission_mode=permission_mode,
            allowed_tools=FULL_TOOLS,
            can_use_tool=self._handle_tool_permission,
            hooks={"PreToolUse": [{"hook_callback": _pre_tool_hook}]},
            debug_stderr=None,
            stderr=lambda _: None,
        )
        self._client = ClaudeSDKClient(options=options)
        await self._client.__aenter__()

    async def _query(self, prompt: str) -> str:
        """Send a prompt to the SDK client, collect text response."""
        await self._client.query(prompt)
        text_parts: list[str] = []
        got_turn_usage = False
        async for message in self._client.receive_response():
            cls_name = type(message).__name__
            if cls_name == "AssistantMessage":
                for block in message.content:
                    if type(block).__name__ == "TextBlock":
                        text_parts.append(block.text)
                # Per-turn usage enables live token updates between tool calls
                usage = getattr(message, "usage", None)
                if usage:
                    self._input_tokens += _usage_get(usage, "input_tokens")
                    self._output_tokens += _usage_get(usage, "output_tokens")
                    self._cache_read_tokens += _usage_get(
                        usage, "cache_read_input_tokens",
                    )
                    got_turn_usage = True
            elif cls_name == "ResultMessage":
                if not got_turn_usage:
                    # Fallback: older CLIs without per-turn AssistantMessage usage
                    usage = getattr(message, "usage", None)
                    if usage:
                        self._input_tokens += _usage_get(usage, "input_tokens")
                        self._output_tokens += _usage_get(usage, "output_tokens")
                        self._cache_read_tokens += _usage_get(
                            usage, "cache_read_input_tokens",
                        )
                    else:
                        logger.debug("ResultMessage has no usage data: %r", message)
        return "\n".join(text_parts)

    async def _handle_tool_permission(self, tool_name, input_data, context):
        """canUseTool callback — bridges AskUserQuestion to inbox."""
        if tool_name == "AskUserQuestion":
            questions_data = input_data.get("questions", [])
            questions = [
                Question(
                    text=q["question"],
                    options=tuple(
                        o["label"] for o in q.get("options", [])
                    ),
                    recommended=0,
                    label=q.get("header", ""),
                )
                for q in questions_data
            ]
            answers = await self.ask_user(questions)

            answer_map: dict[str, str] = {}
            for i, ans in enumerate(answers):
                if i < len(questions_data):
                    q_text = questions_data[i]["question"]
                    opts = questions_data[i].get("options", [])
                    if (
                        ans.selected_option is not None
                        and ans.selected_option < len(opts)
                    ):
                        answer_map[q_text] = opts[ans.selected_option]["label"]
                    elif ans.clarification:
                        answer_map[q_text] = ans.clarification

            try:
                from claude_agent_sdk.types import PermissionResultAllow
            except ImportError:
                from claude_agent_sdk import PermissionResultAllow
            return PermissionResultAllow(
                updated_input={
                    "questions": questions_data,
                    "answers": answer_map,
                },
            )

        # Auto-approve everything else
        try:
            from claude_agent_sdk.types import PermissionResultAllow
        except ImportError:
            from claude_agent_sdk import PermissionResultAllow
        return PermissionResultAllow(updated_input=input_data)

    async def explore(self, task_summary, *, cwd):
        await self._ensure_client(cwd)
        response = await self._query(
            f"Explore this:\n{task_summary}\n\n"
            f"FOCUS ON USER EXPERIENCE:\n"
            f"- What does the user see and do? Describe the flow, screens, interactions.\n"
            f"- What works well? What feels broken or confusing?\n"
            f"- Run the app if possible. Report what you observe, not just what the code says.\n"
            f"- Only mention code files, architecture, or implementation details if the user\n"
            f"  explicitly asked for them. Default to UX-level findings.\n\n"
            f"Report only what you find. Do NOT propose solutions or next steps.\n\n"
            f"FORMAT RULES:\n"
            f"- Use as few markdown ## sections as possible.\n"
            f"- Section headings: 1-2 words only (e.g. 'Flow', 'Gaps', 'UX issues').\n"
            f"- No section may exceed 30 lines.\n"
            f"- Keep bullets SHORT — under 80 chars each. One fact per bullet.\n"
            f"  If a bullet exceeds 80 chars, split into sub-bullets.\n"
            f"- No preamble before the first ## heading.\n"
            f"- End with an 'Open questions' section if anything is unclear.\n"
        )
        return ExploreResult(summary=response, raw=response)

    async def design(self, task_summary, *, cwd):
        await self._ensure_client(cwd)
        response = await self._query(
            f"Based on your exploration, propose a design for: "
            f"{task_summary}\n\n"
            f"If you need to clarify requirements with the user, ask now. "
            f"Describe the approach, key decisions, and tradeoffs."
        )
        return DesignResult(summary=response, raw=response)

    async def plan(self, task_summary, *, cwd):
        await self._ensure_client(cwd)
        response = await self._query(
            f"Create a concrete implementation plan for: "
            f"{task_summary}\n\n"
            f"List the specific files to create/modify, the changes "
            f"needed, and the testing approach. If this is already "
            f"implemented, say so."
        )
        already_done = "already implemented" in response.lower()
        return PlanResult(
            summary=response,
            already_done=already_done,
            reason=response if already_done else "",
            raw=response,
        )

    async def implement(self, plan_result, *, cwd):
        # can_use_tool callback auto-approves all tools — no need for bypassPermissions
        await self._ensure_client(cwd)

        response = await self._query(
            f"Execute the plan. Edit files, run tests, and commit "
            f"your changes.\n\nPlan:\n{plan_result.summary}"
        )

        files_changed = await self._git_diff_files(cwd)
        success = len(files_changed) > 0
        return ImplementResult(
            success=success,
            summary=response,
            files_changed=files_changed,
            error=None if success else "no files changed",
        )

    async def review(self, result, *, cwd):
        await self._ensure_client(cwd)
        response = await self._query(
            f"Review the changes. Run tests and lint.\n"
            f"Files changed: {result.files_changed}\n\n"
            f"End your review with exactly one line:\n"
            f"VERDICT: PASS\n"
            f"or\n"
            f"VERDICT: FAIL\n"
        )
        approved = "VERDICT: PASS" in response.upper()
        return ReviewResult(approved=approved)

    async def rework(self, issues: list[str], *, cwd):
        prompt = "Review found these issues:\n" + "\n".join(f"- {i}" for i in issues)
        prompt += "\nFix them. Run tests. Commit."
        await self._ensure_client(cwd)
        text = await self._query(prompt)
        files = await self._git_diff_files(cwd)
        return ImplementResult(
            success=len(files) > 0,
            summary=text[:200],
            files_changed=files,
        )

    async def shutdown(self):
        if self._client:
            await self._client.__aexit__(None, None, None)
            self._client = None

    @staticmethod
    async def _git_diff_files(cwd: Path) -> list[str]:
        """Get changed files from git diff against the branch point."""
        try:
            from master.worktree.manager import run_git

            status = await run_git("status", "--porcelain", cwd=cwd)
            if status.strip():
                await run_git("add", "-A", cwd=cwd)
                await run_git(
                    "commit", "-m", "wip: agent changes", cwd=cwd,
                )
            merge_base = await run_git(
                "merge-base", "HEAD", "HEAD~1", cwd=cwd,
            )
            diff = await run_git(
                "diff", "--name-only", merge_base.strip(), "HEAD", cwd=cwd,
            )
            return [f for f in diff.strip().split("\n") if f]
        except Exception:
            return []
