from __future__ import annotations

from collections.abc import Iterable

from master.core.models import Notification
from master.ui.stream import StreamRenderer


class SplitLayout:
    @staticmethod
    def render(notifications: Iterable[Notification], pending: Iterable[Notification]) -> str:
        recent = list(notifications)
        inputs = list(pending)
        rendered = [line for item in recent if (line := StreamRenderer.format(item)) is not None]
        lines = ["NOTIFICATIONS", *rendered]
        lines.extend(["", "PENDING INPUTS"])
        lines.extend(f"→ [{item.project}] {item.message}" for item in inputs)
        if not inputs:
            lines.append("(none)")
        return "\n".join(lines)
