from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path

from master.core.enums import TaskStatus
from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType
from master.sessions.pool import SessionPool
from master.worktree.manager import WorktreeManager, run_git

_TERMINAL = {TaskStatus.DONE.value, TaskStatus.CANCELLED.value, TaskStatus.FAILED.value}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


@dataclass(frozen=True, slots=True)
class RecoveryAction:
    task_id: str
    action: str  # "resume", "discard", "rescue"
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

    async def clean_stale_sessions(self) -> int:
        rows = await self._store.fetch_all("SELECT * FROM sessions")
        cleaned = 0
        for row in rows:
            pid = row.get("pid")
            if pid and not _pid_alive(pid):
                await self._store.execute(
                    "DELETE FROM sessions WHERE id = ?", (row["id"],),
                )
                await self._bus.emit(
                    EventType.HYGIENE_SESSION_REAPED,
                    data={"session_id": row["id"], "reason": "stale PID on startup"},
                )
                cleaned += 1
        return cleaned

    async def scan(self) -> list[RecoveryAction]:
        rows = await self._store.fetch_all(
            "SELECT * FROM tasks WHERE status NOT IN (?, ?, ?)",
            (TaskStatus.DONE.value, TaskStatus.CANCELLED.value, TaskStatus.FAILED.value),
        )
        actions: list[RecoveryAction] = []
        for row in rows:
            task_id = row["id"]
            wt_path_str = row.get("worktree_path")
            if wt_path_str:
                has_wt = await self._worktrees.exists(task_id)
                if has_wt:
                    wt_path = Path(wt_path_str)
                    if wt_path.exists() and await self._is_dirty(wt_path):
                        actions.append(RecoveryAction(
                            task_id=task_id, action="rescue",
                            reason="worktree has uncommitted changes",
                        ))
                    else:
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
            elif action.action == "rescue":
                row = await self._store.fetch_one(
                    "SELECT worktree_path FROM tasks WHERE id = ?", (action.task_id,),
                )
                if row and row["worktree_path"]:
                    wt_path = Path(row["worktree_path"])
                    rescue_branch = f"hygiene/rescued/{action.task_id}"
                    try:
                        await run_git("add", "-A", cwd=wt_path)
                        await run_git(
                            "commit", "-m",
                            f"hygiene: rescue uncommitted work from {action.task_id}",
                            cwd=wt_path,
                        )
                        cwd = wt_path.parent.parent
                        current_sha = await run_git("rev-parse", "HEAD", cwd=wt_path)
                        await run_git("branch", rescue_branch, current_sha, cwd=cwd)
                        await self._bus.emit(
                            EventType.HYGIENE_UNCOMMITTED_RESCUED,
                            task_id=action.task_id,
                            data={"branch": rescue_branch},
                        )
                    except RuntimeError:
                        pass
                await self._store.execute(
                    "UPDATE tasks SET status = ? WHERE id = ?",
                    (TaskStatus.QUEUED.value, action.task_id),
                )

    async def _is_dirty(self, wt_path: Path) -> bool:
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "status", "--porcelain",
                cwd=wt_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            return len(stdout.strip()) > 0
        except Exception:
            return False
