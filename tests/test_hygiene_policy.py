from __future__ import annotations

import pytest

from master.hygiene.policy import HygieneConfig, PolicyConfig, resolve_action


def test_hygiene_config_defaults():
    cfg = HygieneConfig()
    assert cfg.enabled is True
    assert cfg.interval == 60
    assert cfg.task_stuck_timeout == 3600
    assert cfg.session_idle_timeout == 900
    assert cfg.worker_stuck_timeout == 1800
    assert cfg.inbox_expiry == 86400
    assert cfg.event_retention == 604800
    assert cfg.completed_retention == 604800


def test_policy_config_defaults():
    p = PolicyConfig()
    assert p.on_planner_crash == "retry"
    assert p.on_process_hung == "kill"
    assert p.on_awaiting_user == "renotify"
    assert p.on_deadlock == "fail"
    assert p.on_uncommitted == "rescue"


def test_resolve_action_planner_crash():
    p = PolicyConfig(on_planner_crash="fail")
    assert resolve_action(p, "planner_crashed") == "fail"


def test_resolve_action_planner_crash_default():
    p = PolicyConfig()
    assert resolve_action(p, "planner_crashed") == "retry"


def test_resolve_action_process_hung():
    p = PolicyConfig()
    assert resolve_action(p, "process_hung") == "kill"


def test_resolve_action_awaiting_user():
    p = PolicyConfig()
    assert resolve_action(p, "awaiting_user") == "renotify"


def test_resolve_action_deadlock():
    p = PolicyConfig()
    assert resolve_action(p, "deadlock") == "fail"


def test_resolve_action_uncommitted():
    p = PolicyConfig()
    assert resolve_action(p, "uncommitted") == "rescue"


def test_resolve_action_unknown_cause_returns_ask():
    p = PolicyConfig()
    assert resolve_action(p, "unknown_thing") == "ask"


def test_resolve_action_custom_overrides():
    p = PolicyConfig(
        on_planner_crash="ask",
        on_process_hung="ask",
        on_deadlock="retry",
    )
    assert resolve_action(p, "planner_crashed") == "ask"
    assert resolve_action(p, "process_hung") == "ask"
    assert resolve_action(p, "deadlock") == "retry"


def test_hygiene_config_custom_policy():
    p = PolicyConfig(on_planner_crash="fail")
    cfg = HygieneConfig(policy=p, interval=30)
    assert cfg.interval == 30
    assert cfg.policy.on_planner_crash == "fail"


def test_hygiene_config_frozen():
    cfg = HygieneConfig()
    with pytest.raises(AttributeError):
        cfg.interval = 99


def test_policy_config_frozen():
    p = PolicyConfig()
    with pytest.raises(AttributeError):
        p.on_planner_crash = "fail"
