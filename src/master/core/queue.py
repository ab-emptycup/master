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
        self._ids: set[str] = set()
        self._pending: dict[str, Notification] = {}
        self._history_revision = 0
        self.history_path = history_path
        self.on_change = on_change
        self._restore_history()

    def _restore_history(self) -> None:
        if not self.history_path.exists():
            return
        with self.history_path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    notification = Notification.from_dict(json.loads(line))
                except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                    continue
                if notification.id in self._ids:
                    continue
                self._ids.add(notification.id)
                self._history.append(notification)

    def _append_history(self, notification: Notification) -> None:
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        with self.history_path.open("ab+") as stream:
            stream.seek(0, 2)
            if stream.tell():
                stream.seek(-1, 2)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")
            stream.write(
                (json.dumps(notification.to_dict(), sort_keys=True) + "\n").encode("utf-8")
            )
        self._ids.add(notification.id)
        self._history.append(notification)

    async def publish(self, notification: Notification) -> None:
        if notification.id in self._ids:
            return
        previous_pending = self._pending.get(notification.id)
        if notification.needs_input:
            self._pending[notification.id] = notification
        try:
            if self.on_change is not None:
                self.on_change(notification)
        except Exception:
            if notification.needs_input:
                if previous_pending is None:
                    self._pending.pop(notification.id, None)
                else:
                    self._pending[notification.id] = previous_pending
            raise
        self._append_history(notification)
        await self._queue.put(notification)

    async def publish_or_replace_pending(self, notification: Notification) -> None:
        if not notification.needs_input:
            raise ValueError("replacement notification must require input")
        matches = [
            item
            for item in self._pending.values()
            if item.project == notification.project and item.context_id == notification.context_id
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

    def clear_history(self) -> None:
        self.history_path.unlink(missing_ok=True)
        self._history.clear()
        self._ids = set(self._pending)
        while not self._queue.empty():
            self._queue.get_nowait()
        self._history_revision += 1

    @property
    def pending(self) -> tuple[Notification, ...]:
        return tuple(self._pending.values())

    @property
    def history(self) -> tuple[Notification, ...]:
        return tuple(self._history)

    @property
    def history_revision(self) -> int:
        return self._history_revision

    def restore_pending(self, notifications: list[Notification]) -> None:
        for notification in notifications:
            if notification.id not in self._ids:
                self._append_history(notification)
        self._pending = {item.id: item for item in notifications}
