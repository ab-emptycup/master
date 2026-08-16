from __future__ import annotations

from dataclasses import dataclass

from master.core.enums import TaskStatus
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.sessions.pool import SessionPool
from master.worktree.manager import WorktreeManager

_TERMINAL = {TaskStatus.DONE.value, TaskStatus.CANCELLED.value, TaskStatus.FAILED.value}


@dataclass(frozen=True, slots=True)
class RecoveryAction:
    task_id: str
    action: str  # "resume", "discard", "prompt_user"
    reason: str


class StartupRecovery:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        pool: SessionPool,
        worktrees: WorktreeManager,
    ) -> None:
        self._store = store
        self._bus = bus
        self._pool = pool
        self._worktrees = worktrees

    async def scan(self) -> list[RecoveryAction]:
        rows = await self._store.fetch_all(
            "SELECT * FROM tasks WHERE status NOT IN (?, ?, ?)",
            (TaskStatus.DONE.value, TaskStatus.CANCELLED.value, TaskStatus.FAILED.value),
        )
        actions: list[RecoveryAction] = []
        for row in rows:
            task_id = row["id"]
            if row.get("worktree_path"):
                has_wt = await self._worktrees.exists(task_id)
                if has_wt:
                    actions.append(RecoveryAction(
                        task_id=task_id, action="resume",
                        reason="worktree exists, can resume planner",
                    ))
                else:
                    actions.append(RecoveryAction(
                        task_id=task_id, action="discard",
                        reason="worktree missing, cannot recover",
                    ))
            else:
                actions.append(RecoveryAction(
                    task_id=task_id, action="resume",
                    reason="no worktree yet, restart planning from scratch",
                ))
        return actions

    async def apply(self, actions: list[RecoveryAction]) -> None:
        for action in actions:
            if action.action == "discard":
                await self._store.execute(
                    "UPDATE tasks SET status = ? WHERE id = ?",
                    (TaskStatus.FAILED.value, action.task_id),
                )
                await self._worktrees.cleanup(action.task_id)
            elif action.action == "resume":
                await self._store.execute(
                    "UPDATE tasks SET status = ? WHERE id = ?",
                    (TaskStatus.QUEUED.value, action.task_id),
                )
