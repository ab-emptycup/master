from __future__ import annotations

from collections.abc import Iterable
from typing import TextIO

from master.core.models import Notification


class StreamRenderer:
    def __init__(self, output: TextIO) -> None:
        self.output = output

    @staticmethod
    def format(notification: Notification) -> str:
        return notification.message

    def render(self, notifications: Iterable[Notification]) -> None:
        for notification in notifications:
            self.output.write(self.format(notification) + "\n")
        self.output.flush()
