from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TextIO

from master.core.models import Notification, NotificationLevel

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

INTERNAL_EVENT = re.compile(
    r"^(?:"
    r"orchestrator started|"
    r"manager (?:started|acknowledged|accepted|queued|requested|parallelized|prioritized|"
    r"scheduling failed|task discovery|task.+was not persisted)|"
    r"worker:\d+ (?:started|completed)|"
    r"reconnected \d+ worker sessions?|"
    r"recovered \d+ retained worker branches?|"
    r"forwarded \d+ feedback items? to workers for \S+|"
    r"worktree (?:isolation unavailable|retained)|"
    r"stashed dirty base changes"
    r")"
)


def present_notification(
    notification: Notification,
    task_title_lookup: TaskTitleLookup | None = None,
) -> StreamPresentation | None:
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
        return StreamPresentation(status, title) if title else None

    if INTERNAL_EVENT.match(notification.message):
        return None

    if (
        notification.project != "master"
        and notification.context_id is None
        and not notification.message.startswith("Master route ")
        and notification.level in {NotificationLevel.SUCCESS, NotificationLevel.ERROR}
    ):
        title = task_title_lookup(notification.project, "") if task_title_lookup else None
        if title:
            status = (
                "completed" if notification.level is NotificationLevel.SUCCESS else "failed"
            )
            return StreamPresentation(status, title)
        return None

    if notification.context_id and notification.project != "master":
        title = (
            task_title_lookup(notification.project, notification.context_id)
            if task_title_lookup is not None
            else None
        )
        if title:
            if notification.context_id in notification.message or re.search(
                r"(?:branch|worktree|worker|manager)(?:\s|:|/)",
                notification.message,
                re.IGNORECASE,
            ):
                return StreamPresentation("needs input", title)
            return StreamPresentation(notification.message, title)
        if notification.context_id in notification.message or re.search(
            r"(?:branch|worktree|worker|manager)(?:\s|:|/)",
            notification.message,
            re.IGNORECASE,
        ):
            return None

    return StreamPresentation(notification.message)


class StreamRenderer:
    def __init__(
        self,
        output: TextIO,
        task_title_lookup: TaskTitleLookup | None = None,
    ) -> None:
        self.output = output
        self.task_title_lookup = task_title_lookup

    @staticmethod
    def format(
        notification: Notification,
        task_title_lookup: TaskTitleLookup | None = None,
    ) -> str | None:
        presentation = present_notification(notification, task_title_lookup)
        if presentation is None:
            return None
        if presentation.task_title is not None:
            return f"  ⚙: {presentation.task_title}  {presentation.message}"
        return presentation.message

    def render(self, notifications: Iterable[Notification]) -> None:
        for notification in notifications:
            rendered = self.format(notification, self.task_title_lookup)
            if rendered is not None:
                self.output.write(rendered + "\n")
        self.output.flush()
