from __future__ import annotations

from collections.abc import Iterable

from master.core.models import Notification
from master.ui.stream import StreamRenderer


class SplitLayout:
    @staticmethod
    def render(notifications: Iterable[Notification], pending: Iterable[Notification]) -> str:
        recent = list(notifications)
        inputs = list(pending)
        lines = ["NOTIFICATIONS", *(StreamRenderer.format(item) for item in recent)]
        lines.extend(["", "PENDING INPUTS"])
        lines.extend(f"→ [{item.project}] {item.message}" for item in inputs)
        if not inputs:
            lines.append("(none)")
        return "\n".join(lines)
