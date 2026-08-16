from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from master.config import MasterConfig, ProjectConfig
from master.core.models import (
    ManagerActivity,
    ManagerPhase,
    Notification,
    NotificationCategory,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
)
from master.core.status import StatusError, StatusService, format_status
from master.tracking.backlog import BacklogStore
from master.tracking.tasks import Task, TaskState

NOW = datetime(2026, 8, 13, 12, 0, tzinfo=UTC)


class FakeRepositoryInspector:
    def inspect_sync(self, path: Path) -> SimpleNamespace:
        return SimpleNamespace(
            dirty=path.name == "beta",
            identity=SimpleNamespace(checkout_id=str(path)),
        )

    def head(self, path: Path) -> tuple[str, str]:
        return "main", ("a" if path.name == "alpha" else "b") * 40


def make_config(tmp_path: Path) -> MasterConfig:
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    alpha.mkdir()
    beta.mkdir()
    return MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(
            ProjectConfig("alpha", alpha, ("a",)),
            ProjectConfig("beta", beta, ("b",)),
        ),
        opencode_command="true",
    )


def task(identifier: str, state: TaskState = TaskState.QUEUED, priority: int = 100) -> Task:
    return Task(
        id=identifier,
        title=f"Task {identifier}",
        state=state,
        priority=priority,
        created_at="2026-08-13T10:00:00+00:00",
        updated_at=f"2026-08-13T11:{int(identifier.rsplit('-', 1)[-1]) % 60:02d}:00+00:00",
    )


def test_snapshot_is_bounded_deterministic_and_reports_truncation(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    backlogs = BacklogStore(config.data_dir / "backlogs")
    backlogs.for_project("alpha").save(
        [task(f"queued-{index}", priority=200 - index) for index in range(25)]
        + [task(f"done-{index}", TaskState.DONE) for index in range(12)]
        + [task(f"failed-{index}", TaskState.FAILED) for index in range(12)]
    )
    state = RuntimeState(
        manager_activity={
            "alpha": ManagerActivity(
                ManagerPhase.PLANNING,
                "queued-0",
                2,
                {"queued-0": {"phase": "planning", "planned_workers": 2}},
                updated_at="2026-08-13T11:59:00+00:00",
            )
        }
    )
    events = [
        Notification(
            "alpha",
            f"event {index}" + ("x" * 600 if index == 34 else ""),
            category=NotificationCategory.DECISION,
            id=f"event-{index:02d}",
            created_at=f"2026-08-13T11:{index:02d}:00+00:00",
        )
        for index in range(35)
    ]
    service = StatusService(
        config,
        state,
        backlogs,
        events,
        clock=lambda: NOW,
        repository_inspector=FakeRepositoryInspector(),
    )

    snapshot = service.snapshot(project="a")

    assert snapshot["schema_version"] == 1
    assert snapshot["runtime_version"] == 8
    assert [row["name"] for row in snapshot["projects"]] == ["alpha"]
    project = snapshot["projects"][0]
    assert len(project["tasks"]["queued"]) == 20
    assert len(project["tasks"]["completed"]) == 10
    assert len(project["tasks"]["failed_cancelled"]) == 10
    assert project["tasks"]["queued"][0]["id"] == "queued-0"
    assert project["repository"]["head"] == "a" * 40
    assert project["manager"]["phase"] == "planning"
    assert len(snapshot["recent_events"]) == 30
    assert snapshot["truncation"]["projects.alpha.tasks.queued"] == 5
    assert snapshot["truncation"]["projects.alpha.tasks.completed"] == 2
    assert snapshot["truncation"]["recent_events"] == 5
    assert snapshot["truncation"]["recent_events.messages"] == 108


def test_selectors_resolve_aliases_and_reject_unknown_targets(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    backlogs = BacklogStore(config.data_dir / "backlogs")
    backlogs.for_project("alpha").save([task("task-1")])
    state = RuntimeState(
        sessions={
            "worker-1": SessionRecord(
                "worker-1",
                SessionRole.WORKER,
                "alpha",
                "http://127.0.0.1:1",
                1,
                SessionStatus.BUSY,
                task_id="task-1",
                assignment="Implement selector tests",
            )
        }
    )
    service = StatusService(
        config,
        state,
        backlogs,
        repository_inspector=FakeRepositoryInspector(),
        clock=lambda: NOW,
    )

    assert service.select("project", "a")["projects"][0]["name"] == "alpha"
    assert service.select("task", "task-1")["projects"][0]["tasks"]["queued"][0][
        "id"
    ] == "task-1"
    assert service.select("manager", "a")["project"] == "alpha"
    assert service.select("worker", "worker-1")["worker"]["task_id"] == "task-1"
    assert "manager" in format_status(service.select("manager", "alpha"))
    with pytest.raises(StatusError, match="unknown project"):
        service.select("project", "missing")
    with pytest.raises(StatusError, match="unknown task"):
        service.select("task", "missing")
    with pytest.raises(StatusError, match="unknown worker"):
        service.select("worker", "missing")


def test_internal_events_and_sensitive_worker_fields_are_explicit(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    backlogs = BacklogStore(config.data_dir / "backlogs")
    state = RuntimeState(
        sessions={
            "worker-1": SessionRecord(
                "worker-1",
                SessionRole.WORKER,
                "alpha",
                "http://127.0.0.1:1",
                1,
                SessionStatus.BUSY,
                task_id="task-1",
                cwd="/secret/worktree",
                session_tail="one\n\n two\nthree\nfour\nfive\nsix\nseven",
            )
        }
    )
    diagnostic = Notification(
        "alpha", "raw diagnostic", category=NotificationCategory.INTERNAL_DIAGNOSTIC
    )
    service = StatusService(
        config,
        state,
        backlogs,
        [diagnostic],
        repository_inspector=FakeRepositoryInspector(),
        clock=lambda: NOW,
    )

    public = service.snapshot(project="alpha", include_sensitive=False)
    internal = service.snapshot(project="alpha", include_internal=True, include_sensitive=True)

    assert public["recent_events"] == []
    assert "worktree" not in public["projects"][0]["workers"][0]
    assert internal["recent_events"][0]["category"] == "internal_diagnostic"
    worker = internal["projects"][0]["workers"][0]
    assert worker["worktree"] == "/secret/worktree"
    assert worker["session_tail"].splitlines() == [
        " two",
        "three",
        "four",
        "five",
        "six",
        "seven",
    ]
    assert internal["truncation"]["workers.worker-1.tail_lines"] == 1
