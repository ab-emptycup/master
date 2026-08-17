from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest

from master.__main__ import main
from master.config import MasterConfig, ProjectConfig
from master.core.models import Notification, NotificationCategory, RuntimeState
from master.core.state import StateStore
from master.monitor import (
    FilePosition,
    NotificationFollower,
    notification_visible,
    progress_deltas,
    run_monitor,
)


def make_config(tmp_path: Path) -> MasterConfig:
    project = tmp_path / "project"
    project.mkdir()
    return MasterConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        projects=(ProjectConfig("alpha", project, ("a",)),),
        opencode_command="true",
    )


def encoded(notification: Notification) -> bytes:
    return json.dumps(notification.to_dict()).encode() + b"\n"


def test_snapshot_only_json_is_one_versioned_line_and_does_not_create_state(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    output = io.StringIO()
    errors = io.StringIO()

    result = run_monitor(
        config,
        json_output=True,
        follow=False,
        stdout=output,
        stderr=errors,
    )

    assert result == 0
    lines = output.getvalue().splitlines()
    assert len(lines) == 1
    document = json.loads(lines[0])
    assert document["schema_version"] == 1
    assert document["type"] == "snapshot"
    assert document["data"]["stale"] is True
    assert errors.getvalue() == ""
    assert not (config.data_dir / "state").exists()


@pytest.mark.skip(reason="monitor CLI not yet wired in v2")
def test_cli_monitor_never_constructs_application_or_mutates_state(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    config_path = tmp_path / "master.toml"
    config_path.write_text(
        f"[master]\ndata_dir = 'data'\n"
        f"[[projects]]\nname = 'alpha'\npath = '{project}'\n",
        encoding="utf-8",
    )

    def fail_application(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("monitor constructed MasterApp")

    monkeypatch.setattr("master.__main__.MasterApp", fail_application)

    assert main(["--config", str(config_path), "monitor", "--json", "--no-follow"]) == 0
    assert json.loads(capsys.readouterr().out)["type"] == "snapshot"
    assert not (tmp_path / "data" / "state").exists()


def test_corrupt_runtime_exits_without_rewriting_or_quarantining(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    state_dir = config.data_dir / "state"
    state_dir.mkdir(parents=True)
    runtime = state_dir / "runtime.json"
    runtime.write_text("not-json", encoding="utf-8")
    errors = io.StringIO()

    result = run_monitor(config, follow=False, stdout=io.StringIO(), stderr=errors)

    assert result == 1
    assert runtime.read_text(encoding="utf-8") == "not-json"
    assert not (state_dir / "runtime.corrupt.json").exists()
    assert "invalid runtime state at" in errors.getvalue()


def test_follower_waits_for_complete_lines_and_skips_malformed_rows(tmp_path: Path) -> None:
    path = tmp_path / "notifications.jsonl"
    first = Notification("alpha", "first", id="first")
    second = Notification("alpha", "second", id="second")
    payload = encoded(first)
    path.write_bytes(payload[:-1])
    diagnostics: list[str] = []
    follower = NotificationFollower(
        path,
        FilePosition(path.stat().st_ino, 0),
        diagnostic=diagnostics.append,
    )

    assert follower.read() == []
    with path.open("ab") as stream:
        stream.write(b"\nnot-json\n" + encoded(second))

    assert [item.id for item in follower.read()] == ["first", "second"]
    assert len(diagnostics) == 1
    assert "malformed notification record" in diagnostics[0]


def test_follower_handles_truncation_replacement_and_deduplicates(tmp_path: Path) -> None:
    path = tmp_path / "notifications.jsonl"
    first = Notification("alpha", "first", id="first")
    second = Notification("alpha", "second", id="second")
    third = Notification("alpha", "third", id="third")
    path.write_bytes(encoded(first))
    follower = NotificationFollower(path, FilePosition(path.stat().st_ino, 0))
    assert [item.id for item in follower.read()] == ["first"]

    path.write_bytes(encoded(first) + encoded(second))
    assert [item.id for item in follower.read()] == ["second"]

    replacement = tmp_path / "replacement"
    replacement.write_bytes(encoded(second) + encoded(third))
    os.replace(replacement, path)
    assert [item.id for item in follower.read()] == ["third"]


def test_filters_require_task_match_and_internal_opt_in() -> None:
    public = Notification(
        "alpha", "progress", task_id="task-1", category=NotificationCategory.WORKER_PROGRESS
    )
    internal = Notification(
        "alpha",
        "trace",
        task_id="task-1",
        category=NotificationCategory.INTERNAL_DIAGNOSTIC,
    )

    assert notification_visible(public, project="alpha", task_id="task-1", internal=False)
    assert not notification_visible(public, project="beta", task_id="task-1", internal=False)
    assert not notification_visible(public, project="alpha", task_id="task-2", internal=False)
    assert not notification_visible(internal, project="alpha", task_id="task-1", internal=False)
    assert notification_visible(internal, project="alpha", task_id="task-1", internal=True)


def test_progress_deltas_emit_only_changed_manager_task_and_worker_rows() -> None:
    project = {
        "name": "alpha",
        "manager": {
            "phase": "working",
            "current_task_id": "task-1",
            "planned_workers": 1,
            "task_phases": {"task-1": {"phase": "workers"}},
            "updated_at": "one",
        },
        "tasks": {
            "active": [
                {
                    "id": "task-1",
                    "state": "started",
                    "held": False,
                    "activity": "workers",
                    "updated_at": "one",
                }
            ]
        },
        "workers": [
            {
                "id": "worker-1",
                "task_id": "task-1",
                "assignment": "build",
                "session_status": "busy",
                "latest_context_tokens": 10,
                "last_activity_at": "one",
            }
        ],
    }
    previous = {"projects": [project]}
    current = json.loads(json.dumps(previous))
    current_project = current["projects"][0]
    current_project["manager"]["phase"] = "reviewing"
    current_project["tasks"]["active"][0]["activity"] = "reviewing"
    current_project["workers"][0]["latest_context_tokens"] = 20

    deltas = progress_deltas(previous, current, task_id="task-1")

    assert [next(iter(item["changes"])) for item in deltas] == ["manager", "task", "worker"]
    assert all(item["schema_version"] == 1 and item["type"] == "progress" for item in deltas)
    assert progress_deltas(current, current, task_id="task-1") == []


def test_snapshot_filters_project_alias_task_and_internal_events(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    state_dir = config.data_dir / "state"
    StateStore(state_dir).save(RuntimeState())
    event = Notification(
        "alpha",
        "private",
        task_id="task-1",
        category=NotificationCategory.INTERNAL_DIAGNOSTIC,
    )
    (state_dir / "notifications.jsonl").write_bytes(encoded(event))
    public = io.StringIO()
    private = io.StringIO()

    assert run_monitor(
        config,
        project="a",
        task_id="task-1",
        json_output=True,
        follow=False,
        stdout=public,
        stderr=io.StringIO(),
    ) == 0
    assert run_monitor(
        config,
        project="alpha",
        task_id="task-1",
        json_output=True,
        follow=False,
        internal=True,
        stdout=private,
        stderr=io.StringIO(),
    ) == 0

    assert json.loads(public.getvalue())["data"]["recent_events"] == []
    events = json.loads(private.getvalue())["data"]["recent_events"]
    assert events[0]["category"] == "internal_diagnostic"
