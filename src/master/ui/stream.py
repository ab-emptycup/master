from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TextIO

from master.core.models import Notification, NotificationCategory, NotificationLevel

TaskTitleLookup = Callable[[str, str], str | None]


@dataclass(frozen=True, slots=True)
class StreamPresentation:
    message: str
    task_title: str | None = None


TASK_UPDATES = (
    (re.compile(r"^queued (?P<id>\S+): (?P<title>.+)$"), "queued"),
    (re.compile(r"^planning (?P<id>\S+): (?P<title>.+)$"), "planning"),
    (
        re.compile(r"^planned \d+ worker tasks? for (?P<id>\S+)$"),
        "planning complete",
    ),
    (
        re.compile(r"^planning attempt \d+ failed for (?P<id>\S+); retrying: .+$"),
        "planning failed; retrying",
    ),
    (re.compile(r"^preempted (?P<id>\S+); returned to queue$"), "returned to queue"),
    (re.compile(r"^task (?P<id>\S+) failed: .+$"), "failed"),
    (re.compile(r"^all workers failed for (?P<id>\S+)$"), "failed"),
    (
        re.compile(r"^feedback received for (?P<id>\S+): (?P<title>.+)$"),
        "feedback received",
    ),
)

INTERNAL_REFERENCE = re.compile(
    r"\b(?P<label>branch|worktree)\s+(?:\S*[/\\]\S*|[0-9a-f]{7,40})",
    re.IGNORECASE,
)


def _task_message(message: str, task_id: str) -> str:
    message = INTERNAL_REFERENCE.sub(lambda match: f"the {match.group('label')}", message)
    message = message.replace(task_id, "this task")
    return re.sub(r"\bworker:\d+\b", "this task", message, flags=re.IGNORECASE)


def present_notification(
    notification: Notification,
    task_title_lookup: TaskTitleLookup | None = None,
    show_task_updates: bool = False,
) -> StreamPresentation | None:
    if notification.category is NotificationCategory.INTERNAL_DIAGNOSTIC:
        return None
    if notification.category in {
        NotificationCategory.REPOSITORY_STATE,
        NotificationCategory.RECOVERY,
        NotificationCategory.SYSTEM_LIFECYCLE,
    }:
        return None
    if (
        notification.category
        in {NotificationCategory.TASK_LIFECYCLE, NotificationCategory.WORKER_PROGRESS}
        and not show_task_updates
    ):
        return None
    if notification.use_theme_foreground:
        return StreamPresentation(notification.message)

    for pattern, status in TASK_UPDATES:
        match = pattern.fullmatch(notification.message)
        if match is None:
            continue
        task_id = match.group("id")
        title = match.groupdict().get("title")
        if not title and task_title_lookup is not None:
            title = task_title_lookup(notification.project, task_id)
        return StreamPresentation(status, title or task_id)

    if (
        notification.project != "master"
        and notification.context_id is None
        and not notification.message.startswith("Master route ")
        and notification.level in {NotificationLevel.SUCCESS, NotificationLevel.ERROR}
    ):
        title = task_title_lookup(notification.project, "") if task_title_lookup else None
        if title:
            status = "completed" if notification.level is NotificationLevel.SUCCESS else "failed"
            return StreamPresentation(status, title)
        if notification.category is NotificationCategory.FAILURE:
            return StreamPresentation(notification.message)
        return None

    if notification.context_id and notification.project != "master":
        title = (
            task_title_lookup(notification.project, notification.context_id)
            if task_title_lookup is not None
            else None
        )
        if title:
            if notification.level in {NotificationLevel.SUCCESS, NotificationLevel.ERROR}:
                status = (
                    "completed" if notification.level is NotificationLevel.SUCCESS else "failed"
                )
                return StreamPresentation(status, title)
            return StreamPresentation(
                _task_message(notification.message, notification.context_id), title
            )
        if notification.context_id in notification.message or INTERNAL_REFERENCE.search(
            notification.message
        ):
            if notification.category is NotificationCategory.FAILURE:
                return StreamPresentation(
                    _task_message(notification.message, notification.context_id)
                )
            return None

    return StreamPresentation(notification.message)


class StreamRenderer:
    def __init__(
        self,
        output: TextIO,
        task_title_lookup: TaskTitleLookup | None = None,
        show_task_updates: bool | Callable[[], bool] = False,
    ) -> None:
        self.output = output
        self.task_title_lookup = task_title_lookup
        self.show_task_updates = show_task_updates

    @staticmethod
    def format(
        notification: Notification,
        task_title_lookup: TaskTitleLookup | None = None,
        show_task_updates: bool = False,
    ) -> str | None:
        presentation = present_notification(notification, task_title_lookup, show_task_updates)
        if presentation is None:
            return None
        if notification.use_theme_foreground:
            return "  " + presentation.message.replace("\n", "\n  ")
        if presentation.task_title is not None:
            return f"  ⚙: {presentation.task_title}  {presentation.message}"
        return presentation.message

    def render(self, notifications: Iterable[Notification]) -> None:
        show_task_updates = (
            self.show_task_updates()
            if callable(self.show_task_updates)
            else self.show_task_updates
        )
        for notification in notifications:
            rendered = self.format(notification, self.task_title_lookup, show_task_updates)
            if rendered is not None:
                self.output.write(rendered + "\n")
        self.output.flush()
