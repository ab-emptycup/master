from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from master.core.models import Notification, now_iso


class NotificationBus:
    def __init__(
        self,
        history_path: Path,
        history_limit: int = 500,
        on_change: Callable[[Notification | None], None] | None = None,
        hidden_before: str | None = None,
    ) -> None:
        self._queue: asyncio.Queue[Notification] = asyncio.Queue()
        self._history: deque[Notification] = deque(maxlen=history_limit)
        self._ids: set[str] = set()
        self._pending: dict[str, Notification] = {}
        self._pending_state_authoritative = False
        self._history_revision = 0
        self._hidden_before = hidden_before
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
        if notification.needs_input:
            notification.pending_id = notification.pending_id or notification.id
            notification.pending_revision = notification.pending_revision or 1
        pending_key = notification.pending_id or notification.id
        previous_pending = self._pending.get(pending_key)
        if notification.needs_input:
            self._pending[pending_key] = notification
        try:
            if self.on_change is not None:
                self.on_change(notification)
        except Exception:
            if notification.needs_input:
                if previous_pending is None:
                    self._pending.pop(pending_key, None)
                else:
                    self._pending[pending_key] = previous_pending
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
            self._pending.pop(duplicate.pending_id or duplicate.id, None)
        notification.pending_id = existing.pending_id or existing.id
        notification.pending_revision = (existing.pending_revision or 1) + 1
        notification.supersedes_notification_id = existing.id
        await self.publish(notification)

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
        if notification is None:
            key = next(
                (
                    pending_id
                    for pending_id, item in self._pending.items()
                    if item.id == notification_id
                ),
                None,
            )
            if key is not None:
                notification = self._pending.pop(key)
        if notification is not None and self.on_change is not None:
            self.on_change(None)
        return notification

    def clear_pending(self) -> None:
        if self._pending:
            self._pending.clear()
            if self.on_change is not None:
                self.on_change(None)

    def clear_history(self, hidden_before: str | None = None) -> str:
        self._hidden_before = hidden_before or now_iso()
        while not self._queue.empty():
            self._queue.get_nowait()
        self._history_revision += 1
        if self.on_change is not None:
            self.on_change(None)
        return self._hidden_before

    def set_hidden_before(self, hidden_before: str | None) -> None:
        if hidden_before == self._hidden_before:
            return
        self._hidden_before = hidden_before
        self._history_revision += 1

    def _visible(self, notification: Notification) -> bool:
        if self._hidden_before is None:
            return True
        try:
            return datetime.fromisoformat(notification.created_at) > datetime.fromisoformat(
                self._hidden_before
            )
        except ValueError:
            return True

    @property
    def pending(self) -> tuple[Notification, ...]:
        return tuple(self._pending.values())

    @property
    def history(self) -> tuple[Notification, ...]:
        return tuple(
            item
            for item in self._history
            if self._visible(item) and self._is_current_pending_presentation(item)
        )

    @property
    def event_history(self) -> tuple[Notification, ...]:
        return tuple(self._history)

    def _is_current_pending_presentation(self, notification: Notification) -> bool:
        if not self._pending_state_authoritative or not notification.needs_input:
            return True
        pending_id = notification.pending_id or notification.id
        current = self._pending.get(pending_id)
        if current is None:
            return False
        return notification.id == current.id

    @property
    def history_revision(self) -> int:
        return self._history_revision

    def restore_pending(self, notifications: list[Notification]) -> None:
        for notification in notifications:
            notification.pending_id = notification.pending_id or notification.id
            notification.pending_revision = notification.pending_revision or 1
            if notification.id not in self._ids:
                self._append_history(notification)
        self._pending = {item.pending_id or item.id: item for item in notifications}
        self._pending_state_authoritative = True
