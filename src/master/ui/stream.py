from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import TextIO

from master.core.models import Notification


class StreamRenderer:
    def __init__(self, output: TextIO) -> None:
        self.output = output

    @staticmethod
    def format(notification: Notification) -> str:
        timestamp = datetime.fromisoformat(notification.created_at).astimezone().strftime("%H:%M")
        marker = "→" if notification.needs_input else " "
        return (
            f"{marker} {timestamp} [{notification.project}] "
            f"[{notification.level.value}] {notification.message}"
        )

    def render(self, notifications: Iterable[Notification]) -> None:
        for notification in notifications:
            self.output.write(self.format(notification) + "\n")
        self.output.flush()
