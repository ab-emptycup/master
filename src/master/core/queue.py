from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Callable
from pathlib import Path

from master.core.models import Notification


class NotificationBus:
    def __init__(
        self,
        history_path: Path,
        history_limit: int = 500,
        on_change: Callable[[Notification | None], None] | None = None,
    ) -> None:
        self._queue: asyncio.Queue[Notification] = asyncio.Queue()
        self._history: deque[Notification] = deque(maxlen=history_limit)
        self._pending: dict[str, Notification] = {}
        self.history_path = history_path
        self.on_change = on_change

    async def publish(self, notification: Notification) -> None:
        self._history.append(notification)
        if notification.needs_input:
            self._pending[notification.id] = notification
        if self.on_change is not None:
            self.on_change(notification)
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        with self.history_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(notification.to_dict(), sort_keys=True) + "\n")
        await self._queue.put(notification)

    async def publish_or_replace_pending(self, notification: Notification) -> None:
        if not notification.needs_input:
            raise ValueError("replacement notification must require input")
        matches = [
            item
            for item in self._pending.values()
            if item.project == notification.project
            and item.context_id == notification.context_id
        ]
        existing = matches[-1] if matches else None
        if existing is None:
            await self.publish(notification)
            return
        for duplicate in matches[:-1]:
            self._pending.pop(duplicate.id, None)
        notification.id = existing.id
        self._pending[existing.id] = notification
        if self.on_change is not None:
            self.on_change(notification)

    async def next_batch(self, window: float) -> list[Notification]:
        first = await self._queue.get()
        batch = [first]
        if window <= 0:
            return batch
        deadline = asyncio.get_running_loop().time() + window
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                batch.append(await asyncio.wait_for(self._queue.get(), remaining))
            except TimeoutError:
                break
        return batch

    def resolve(self, notification_id: str) -> Notification | None:
        notification = self._pending.pop(notification_id, None)
        if notification is not None and self.on_change is not None:
            self.on_change(None)
        return notification

    @property
    def pending(self) -> tuple[Notification, ...]:
        return tuple(self._pending.values())

    @property
    def history(self) -> tuple[Notification, ...]:
        return tuple(self._history)

    def restore_pending(self, notifications: list[Notification]) -> None:
        self._pending = {item.id: item for item in notifications}
