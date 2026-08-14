from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from pathlib import Path

from master.tracking.tasks import (
    FeedbackStatus,
    Task,
    TaskFeedback,
    TaskKind,
    TaskSource,
    TaskState,
)

HEADER = re.compile(r"^## \[(queued|started|done|failed|cancelled)] ([^ ]+) - (.+)$")
FIELD = re.compile(r"^- ([a-z_]+):\s*(.*)$")


class Backlog:
    def __init__(self, path: Path, project: str) -> None:
        self.path = path
        self.project = project

    def load(self) -> list[Task]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        tasks: list[Task] = []
        index = 0
        while index < len(lines):
            match = HEADER.match(lines[index])
            if match is None:
                index += 1
                continue
            state, task_id, title = match.groups()
            index += 1
            fields: dict[str, str] = {}
            while index < len(lines) and (field_match := FIELD.match(lines[index])) is not None:
                key, value = field_match.groups()
                fields[key] = value
                index += 1
            if index < len(lines) and lines[index] == "":
                index += 1
            description: list[str] = []
            while index < len(lines) and not HEADER.match(lines[index]):
                description.append(lines[index])
                index += 1
            while description and description[-1] == "":
                description.pop()
            description = [line[1:] if line.startswith("\\## [") else line for line in description]
            tasks.append(self._task_from_parts(state, task_id, title, fields, description))
        return tasks

    def save(self, tasks: list[Task]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        content = [f"# {self.project} backlog", ""]
        for task in tasks:
            content.extend(self._render(task))
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text("\n".join(content).rstrip() + "\n", encoding="utf-8")
        os.replace(temporary, self.path)

    def add(self, task: Task) -> Task:
        tasks = self.load()
        if any(existing.id == task.id for existing in tasks):
            raise ValueError(f"duplicate task id: {task.id}")
        tasks.append(task)
        self.save(tasks)
        return task

    def get(self, task_id: str) -> Task:
        for task in self.load():
            if task.id == task_id:
                return task
        raise KeyError(task_id)

    def replace(self, task: Task) -> None:
        tasks = self.load()
        for index, existing in enumerate(tasks):
            if existing.id == task.id:
                tasks[index] = task
                self.save(tasks)
                return
        raise KeyError(task.id)

    def transition(self, task_id: str, target: TaskState) -> Task:
        task = self.get(task_id).transition(target)
        self.replace(task)
        return task

    def add_feedback(
        self,
        task_id: str,
        text: str,
        status: FeedbackStatus = FeedbackStatus.RECEIVED,
        feedback_id: str | None = None,
    ) -> TaskFeedback:
        current = self.get(task_id)
        existing = next(
            (
                item
                for item in current.feedback
                if feedback_id is not None and item.id == feedback_id
            ),
            None,
        )
        if existing is not None:
            return existing
        task = current.add_feedback(text, status, feedback_id)
        self.replace(task)
        return task.feedback[-1]

    def update_feedback(self, task_id: str, feedback_id: str, status: FeedbackStatus) -> None:
        self.replace(self.get(task_id).update_feedback(feedback_id, status))

    def eligible(self, excluded_task_ids: set[str] | None = None) -> list[Task]:
        tasks = self.load()
        by_id = {task.id: task for task in tasks}
        excluded = excluded_task_ids or set()
        return sorted(
            (task for task in tasks if task.id not in excluded and task.is_eligible(by_id)),
            key=lambda task: (-task.priority, task.created_at),
        )

    def remove_failed(self) -> tuple[str, ...]:
        tasks = self.load()
        failed_ids = tuple(task.id for task in tasks if task.state is TaskState.FAILED)
        removed = set(failed_ids)
        surviving = [
            replace(task, blockers=tuple(item for item in task.blockers if item not in removed))
            for task in tasks
            if task.id not in removed
        ]
        held_by: dict[str, list[str]] = {task.id: [] for task in surviving}
        for task in surviving:
            for blocker in task.blockers:
                if blocker in held_by:
                    held_by[blocker].append(task.id)
        cleaned = [replace(task, holds=tuple(held_by[task.id])) for task in surviving]
        if cleaned != tasks:
            self.save(cleaned)
        return failed_ids

    @staticmethod
    def _render(task: Task) -> list[str]:
        blockers = ", ".join(task.blockers) or "-"
        holds = ", ".join(task.holds) or "-"
        description = [
            f"\\{line}" if HEADER.match(line) else line for line in task.description.splitlines()
        ]
        feedback = json.dumps(
            [
                {
                    "id": item.id,
                    "text": item.text,
                    "status": item.status.value,
                    "created_at": item.created_at,
                }
                for item in task.feedback
            ],
            separators=(",", ":"),
        )
        return [
            f"## [{task.state.value}] {task.id} - {task.title}",
            f"- kind: {task.kind.value}",
            f"- source: {task.source.value}",
            f"- priority: {task.priority}",
            f"- blockers: {blockers}",
            f"- holds: {holds}",
            f"- feedback: {feedback}",
            f"- created_at: {task.created_at}",
            f"- updated_at: {task.updated_at}",
            "",
            *description,
            "",
        ]

    @staticmethod
    def _task_from_parts(
        state: str,
        task_id: str,
        title: str,
        fields: dict[str, str],
        description: list[str],
    ) -> Task:
        required = {"kind", "source", "priority", "created_at", "updated_at"}
        missing = required - fields.keys()
        if missing:
            raise ValueError(f"task {task_id} is missing fields: {', '.join(sorted(missing))}")

        def references(name: str) -> tuple[str, ...]:
            value = fields.get(name, "-")
            return () if value in {"", "-"} else tuple(item.strip() for item in value.split(","))

        feedback_rows = json.loads(fields.get("feedback", "[]"))
        feedback = tuple(
            TaskFeedback(
                id=str(row["id"]),
                text=str(row["text"]),
                status=FeedbackStatus(row.get("status", "received")),
                created_at=str(row["created_at"]),
            )
            for row in feedback_rows
            if isinstance(row, dict)
        )

        return Task(
            id=task_id,
            title=title,
            description="\n".join(description),
            kind=TaskKind(fields["kind"]),
            state=TaskState(state),
            source=TaskSource(fields["source"]),
            priority=int(fields["priority"]),
            blockers=references("blockers"),
            holds=references("holds"),
            created_at=fields["created_at"],
            updated_at=fields["updated_at"],
            feedback=feedback,
        )


class BacklogStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def for_project(self, project: str) -> Backlog:
        return Backlog(self.directory / f"{project}.md", project)

    def repair_holds(self, project: str) -> None:
        backlog = self.for_project(project)
        tasks = backlog.load()
        held_by: dict[str, list[str]] = {task.id: [] for task in tasks}
        for task in tasks:
            for blocker in task.blockers:
                if blocker in held_by:
                    held_by[blocker].append(task.id)
        repaired = [replace(task, holds=tuple(held_by[task.id])) for task in tasks]
        if repaired != tasks:
            backlog.save(repaired)
