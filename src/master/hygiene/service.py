from __future__ import annotations

import asyncio
from pathlib import Path

from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType

TERMINAL_STATUSES = {"done", "failed", "cancelled"}


async def _run_git(*args: str, cwd: Path) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {stderr.decode().strip()}")
    return stdout.decode().strip()


async def _is_dirty(worktree_path: Path) -> bool:
    output = await _run_git("status", "--porcelain", cwd=worktree_path)
    return bool(output.strip())


class GitCleaner:
    def __init__(self, store: Store, bus: EventBus) -> None:
        self._store = store
        self._bus = bus

    async def clean_branches(self, project_path: Path) -> int:
        """Delete m/* branches whose tasks are terminal or missing from DB."""
        try:
            output = await _run_git("branch", "--list", "m/*", cwd=project_path)
        except RuntimeError:
            return 0

        if not output.strip():
            return 0

        count = 0
        for line in output.splitlines():
            branch = line.strip().lstrip("* ")
            if not branch or not branch.startswith("m/"):
                continue

            parts = branch.split("/")
            if len(parts) < 3:
                continue
            task_id = parts[1]

            row = await self._store.fetch_one(
                "SELECT status FROM tasks WHERE id = ?", (task_id,),
            )
            if row and row["status"] not in TERMINAL_STATUSES:
                continue

            try:
                await _run_git("branch", "-D", branch, cwd=project_path)
                count += 1
            except RuntimeError:
                pass

        if count > 0:
            await self._bus.emit(
                EventType.HYGIENE_BRANCH_CLEANED,
                data={"count": count, "project": str(project_path)},
            )
        return count

    async def clean_worktrees(self, project_path: Path) -> tuple[int, int]:
        """Remove orphaned worktrees. Rescue uncommitted changes to orphan branches.

        Returns (cleaned_count, rescued_count).
        """
        wt_dir = project_path / ".worktrees"
        if not wt_dir.exists():
            return 0, 0

        cleaned = 0
        rescued = 0

        for entry in sorted(wt_dir.iterdir()):
            if not entry.is_dir():
                continue

            task_id = entry.name
            row = await self._store.fetch_one(
                "SELECT status FROM tasks WHERE id = ?", (task_id,),
            )
            if row and row["status"] not in TERMINAL_STATUSES:
                continue

            # Task is terminal or not in DB — safe to clean
            if await _is_dirty(entry):
                await self._rescue_to_orphan_branch(project_path, entry, task_id)
                rescued += 1

            try:
                await _run_git("worktree", "remove", str(entry), "--force", cwd=project_path)
            except RuntimeError:
                # If git worktree remove fails, try manual removal
                import shutil
                shutil.rmtree(entry, ignore_errors=True)

            cleaned += 1
            await self._bus.emit(
                EventType.HYGIENE_WORKTREE_CLEANED,
                task_id=task_id,
                data={"path": str(entry)},
            )

        return cleaned, rescued

    async def _rescue_to_orphan_branch(
        self, project_path: Path, worktree_path: Path, task_id: str,
    ) -> str:
        rescue_branch = f"hygiene/rescued/{task_id}"

        await _run_git("add", "-A", cwd=worktree_path)
        await _run_git(
            "commit", "-m", f"hygiene: rescue uncommitted work from {task_id}",
            "--allow-empty",
            cwd=worktree_path,
        )
        head = await _run_git("rev-parse", "HEAD", cwd=worktree_path)
        try:
            await _run_git("branch", rescue_branch, head, cwd=project_path)
        except RuntimeError:
            # Branch already exists — force update
            await _run_git("branch", "-f", rescue_branch, head, cwd=project_path)

        await self._bus.emit(
            EventType.HYGIENE_UNCOMMITTED_RESCUED,
            task_id=task_id,
            data={"branch": rescue_branch, "path": str(worktree_path)},
        )
        return rescue_branch
