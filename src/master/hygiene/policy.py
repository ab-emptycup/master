from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class PolicyConfig:
    on_planner_crash: str = "retry"
    on_process_hung: str = "kill"
    on_awaiting_user: str = "renotify"
    on_deadlock: str = "fail"
    on_uncommitted: str = "rescue"


@dataclass(frozen=True, slots=True)
class HygieneConfig:
    enabled: bool = True
    interval: int = 60
    session_idle_timeout: int = 900
    task_stuck_timeout: int = 3600
    worker_stuck_timeout: int = 1800
    inbox_expiry: int = 86400
    event_retention: int = 604800
    completed_retention: int = 604800
    policy: PolicyConfig = field(default_factory=PolicyConfig)


_CAUSE_TO_FIELD: dict[str, str] = {
    "planner_crashed": "on_planner_crash",
    "process_hung": "on_process_hung",
    "awaiting_user": "on_awaiting_user",
    "deadlock": "on_deadlock",
    "uncommitted": "on_uncommitted",
}


def resolve_action(policy: PolicyConfig, root_cause: str) -> str:
    field_name = _CAUSE_TO_FIELD.get(root_cause)
    if field_name is None:
        return "ask"
    return getattr(policy, field_name, "ask")
