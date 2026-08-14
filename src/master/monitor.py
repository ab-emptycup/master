from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from master.config import MasterConfig
from master.core.models import Notification, NotificationCategory, now_iso
from master.core.state import StateStore
from master.core.status import StatusError, StatusService, format_status
from master.tracking.backlog import BacklogStore

MONITOR_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class FilePosition:
    inode: int | None
    offset: int


class NotificationFollower:
    def __init__(
        self,
        path: Path,
        position: FilePosition | None = None,
        *,
        diagnostic: Callable[[str], None] | None = None,
    ) -> None:
        self.path = path
        self.position = position or self.capture(path)
        self._partial = b""
        self._seen: set[str] = set()
        self._diagnostic = diagnostic or (lambda _: None)
        self._anchor_start, self._anchor = self._read_anchor()

    @staticmethod
    def capture(path: Path) -> FilePosition:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return FilePosition(None, 0)
        return FilePosition(stat.st_ino, stat.st_size)

    def remember(self, notification_id: str) -> None:
        if notification_id in self._seen:
            return
        self._seen.add(notification_id)

    def read(self) -> list[Notification]:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            if self.position.inode is not None:
                self.position = FilePosition(None, 0)
                self._partial = b""
            return []
        rewritten = False
        if self.position.inode == stat.st_ino and self._anchor:
            with self.path.open("rb") as stream:
                stream.seek(self._anchor_start)
                rewritten = stream.read(len(self._anchor)) != self._anchor
        if self.position.inode != stat.st_ino or stat.st_size < self.position.offset or rewritten:
            self.position = FilePosition(stat.st_ino, 0)
            self._partial = b""
        with self.path.open("rb") as stream:
            stream.seek(self.position.offset)
            chunk = stream.read()
        self.position = FilePosition(stat.st_ino, self.position.offset + len(chunk))
        self._anchor_start, self._anchor = self._read_anchor()
        data = self._partial + chunk
        records = data.split(b"\n")
        self._partial = records.pop()
        notifications = []
        for raw in records:
            raw = raw.rstrip(b"\r")
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise TypeError("record root is not an object")
                notification = Notification.from_dict(parsed)
            except (
                UnicodeDecodeError,
                json.JSONDecodeError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                self._diagnostic(f"malformed notification record skipped: {exc}")
                continue
            if notification.id in self._seen:
                continue
            self.remember(notification.id)
            notifications.append(notification)
        return notifications

    def _read_anchor(self) -> tuple[int, bytes]:
        if self.position.inode is None or self.position.offset <= 0:
            return 0, b""
        start = max(0, self.position.offset - 64)
        try:
            with self.path.open("rb") as stream:
                stream.seek(start)
                return start, stream.read(self.position.offset - start)
        except FileNotFoundError:
            return 0, b""


def read_notification_history(
    path: Path,
    limit: int,
    *,
    diagnostic: Callable[[str], None] | None = None,
) -> tuple[list[Notification], set[str]]:
    report = diagnostic or (lambda _: None)
    if not path.exists() or limit <= 0:
        return [], set()
    with path.open("rb") as stream:
        data = stream.read(limit)
    if not data.endswith(b"\n"):
        newline = data.rfind(b"\n")
        data = data[: newline + 1] if newline >= 0 else b""
    rows: list[Notification] = []
    identifiers: set[str] = set()
    for raw in data.splitlines():
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise TypeError("record root is not an object")
            notification = Notification.from_dict(parsed)
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            report(f"malformed notification record skipped: {exc}")
            continue
        if notification.id in identifiers:
            continue
        identifiers.add(notification.id)
        rows.append(notification)
    return rows, identifiers


def notification_visible(
    notification: Notification,
    *,
    project: str | None,
    task_id: str | None,
    internal: bool,
) -> bool:
    if notification.category is NotificationCategory.INTERNAL_DIAGNOSTIC and not internal:
        return False
    if project is not None and notification.project != project:
        return False
    return task_id is None or notification.task_id == task_id


def progress_deltas(
    previous: dict[str, Any],
    current: dict[str, Any],
    *,
    task_id: str | None = None,
) -> list[dict[str, Any]]:
    deltas: list[dict[str, Any]] = []
    before_projects = {row["name"]: row for row in previous.get("projects", [])}
    after_projects = {row["name"]: row for row in current.get("projects", [])}
    for project in sorted(before_projects.keys() | after_projects.keys()):
        before = before_projects.get(project, {})
        after = after_projects.get(project, {})
        before_manager = _manager_progress(before.get("manager"))
        after_manager = _manager_progress(after.get("manager"))
        manager_relevant = task_id is None or _manager_has_task(
            before.get("manager"), task_id
        ) or _manager_has_task(after.get("manager"), task_id)
        if manager_relevant and before_manager != after_manager:
            deltas.append(
                _progress(project, None, None, {"manager": _change(before_manager, after_manager)})
            )

        before_tasks = _task_map(before)
        after_tasks = _task_map(after)
        for identifier in sorted(before_tasks.keys() | after_tasks.keys()):
            if task_id is not None and identifier != task_id:
                continue
            old = before_tasks.get(identifier)
            new = after_tasks.get(identifier)
            if old != new:
                deltas.append(
                    _progress(project, identifier, None, {"task": _change(old, new)})
                )

        before_workers = {row["id"]: _worker_progress(row) for row in before.get("workers", [])}
        after_workers = {row["id"]: _worker_progress(row) for row in after.get("workers", [])}
        for identifier in sorted(before_workers.keys() | after_workers.keys()):
            old = before_workers.get(identifier)
            new = after_workers.get(identifier)
            worker_task = (new or old or {}).get("task_id")
            if task_id is not None and worker_task != task_id:
                continue
            if old != new:
                deltas.append(
                    _progress(project, worker_task, identifier, {"worker": _change(old, new)})
                )
    return deltas


def run_monitor(
    config: MasterConfig,
    *,
    project: str | None = None,
    task_id: str | None = None,
    json_output: bool = False,
    follow: bool = True,
    internal: bool = False,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    poll_interval: float = 0.25,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    state_store = StateStore(config.data_dir / "state")
    notification_path = config.data_dir / "state" / "notifications.jsonl"

    def diagnostic(message: str) -> None:
        print(f"master monitor: {message}", file=stderr, flush=True)

    cursor = NotificationFollower.capture(notification_path)
    history, identifiers = read_notification_history(
        notification_path, cursor.offset, diagnostic=diagnostic
    )
    try:
        state = state_store.load_read_only()
    except ValueError as exc:
        diagnostic(str(exc))
        return 1
    service = StatusService(
        config,
        state,
        BacklogStore(config.data_dir / "backlogs"),
        history,
    )
    try:
        canonical_project = service.resolve_project(project).name if project else None
        snapshot = service.snapshot(
            project=canonical_project,
            task_id=task_id,
            include_internal=internal,
            include_sensitive=internal,
        )
    except StatusError as exc:
        diagnostic(str(exc))
        return 1
    snapshot["stale"] = not state_store.path.exists()
    try:
        _emit_snapshot(snapshot, json_output, stdout)
    except BrokenPipeError:
        return 0
    if not follow:
        return 0

    follower = NotificationFollower(notification_path, cursor, diagnostic=diagnostic)
    for identifier in identifiers:
        follower.remember(identifier)
    previous = snapshot
    runtime_signature = _file_signature(state_store.path)
    while True:
        try:
            for notification in follower.read():
                if notification_visible(
                    notification,
                    project=canonical_project,
                    task_id=task_id,
                    internal=internal,
                ):
                    _emit_event(notification, json_output, stdout)
            signature = _file_signature(state_store.path)
            if signature != runtime_signature:
                runtime_signature = signature
                try:
                    state = state_store.load_read_only()
                except ValueError as exc:
                    diagnostic(str(exc))
                    return 1
                service = StatusService(
                    config,
                    state,
                    BacklogStore(config.data_dir / "backlogs"),
                    (),
                )
                current = service.snapshot(
                    project=canonical_project,
                    task_id=task_id,
                    include_internal=internal,
                    include_sensitive=internal,
                )
                current["stale"] = signature is None
                for delta in progress_deltas(previous, current, task_id=task_id):
                    _emit_progress(delta, json_output, stdout)
                previous = current
            sleep(poll_interval)
        except BrokenPipeError:
            return 0


def _emit_snapshot(snapshot: dict[str, Any], json_output: bool, output: TextIO) -> None:
    if json_output:
        _write_json(
            {"schema_version": MONITOR_SCHEMA_VERSION, "type": "snapshot", "data": snapshot},
            output,
        )
    else:
        print(format_status(snapshot), file=output, flush=True)


def _emit_event(notification: Notification, json_output: bool, output: TextIO) -> None:
    if json_output:
        _write_json(
            {
                "schema_version": MONITOR_SCHEMA_VERSION,
                "type": "event",
                "event": notification.to_dict(),
            },
            output,
        )
    else:
        timestamp = (
            notification.created_at[11:19]
            if len(notification.created_at) >= 19
            else notification.created_at
        )
        print(
            f"[{timestamp}] {notification.project} {notification.category.value}: "
            f"{notification.message}",
            file=output,
            flush=True,
        )


def _emit_progress(delta: dict[str, Any], json_output: bool, output: TextIO) -> None:
    if json_output:
        _write_json(delta, output)
    else:
        target = delta.get("worker_id") or delta.get("task_id") or "manager"
        print(
            f"[{delta['observed_at'][11:19]}] {delta['project']} progress {target}: "
            f"{json.dumps(delta['changes'], sort_keys=True, separators=(',', ':'))}",
            file=output,
            flush=True,
        )


def _write_json(value: dict[str, Any], output: TextIO) -> None:
    output.write(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n")
    output.flush()


def _progress(
    project: str,
    task_id: str | None,
    worker_id: str | None,
    changes: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": MONITOR_SCHEMA_VERSION,
        "type": "progress",
        "observed_at": now_iso(),
        "project": project,
        "task_id": task_id,
        "worker_id": worker_id,
        "changes": changes,
    }


def _change(before: Any, after: Any) -> dict[str, Any]:
    return {"before": before, "after": after}


def _manager_progress(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {
        key: value.get(key)
        for key in ("phase", "current_task_id", "planned_workers", "task_phases", "updated_at")
    }


def _manager_has_task(value: Any, task_id: str) -> bool:
    return isinstance(value, dict) and (
        value.get("current_task_id") == task_id or task_id in value.get("task_phases", {})
    )


def _task_map(project: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        row["id"]: row
        for rows in project.get("tasks", {}).values()
        for row in rows
    }


def _worker_progress(value: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value.get(key)
        for key in (
            "task_id",
            "assignment",
            "session_status",
            "artifact_status",
            "base_revision",
            "worker_revision",
            "latest_context_tokens",
            "last_activity_at",
            "stale_activity",
            "error",
            "updated_at",
        )
    }


def _file_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size
