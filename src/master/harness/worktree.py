from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


@dataclass(frozen=True, slots=True)
class Worktree:
    path: Path
    branch: str


class WorktreeManager:
    def __init__(self, directory: Path, enabled: bool = True) -> None:
        self.directory = directory
        self.enabled = enabled
        self._lock = asyncio.Lock()

    async def create(self, project: str, repo: Path, task_id: str, index: int) -> Worktree:
        if not self.enabled:
            return Worktree(repo, "current")
        if not await self.can_isolate(repo):
            raise RuntimeError(f"worktree isolation unavailable for {repo}")
        safe_project = re.sub(r"[^a-zA-Z0-9_-]+", "-", project)
        safe_task = re.sub(r"[^a-zA-Z0-9_-]+", "-", task_id)
        suffix = uuid4().hex[:6]
        path = self.directory / safe_project / safe_task / f"{index}-{suffix}"
        branch = f"master/{safe_task}/{index}-{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            process = await asyncio.create_subprocess_exec(
                "git",
                "worktree",
                "add",
                "-b",
                branch,
                str(path),
                "HEAD",
                cwd=repo,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await process.communicate()
        if process.returncode != 0:
            raise RuntimeError(f"unable to create worktree {branch}: {stderr.decode().strip()}")
        return Worktree(path, branch)

    async def can_isolate(self, repo: Path) -> bool:
        if not self.enabled:
            return False
        process = await asyncio.create_subprocess_exec(
            "git",
            "rev-parse",
            "--verify",
            "HEAD",
            cwd=repo,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await process.communicate()
        if process.returncode != 0 or not stdout.strip():
            return False
        status = await asyncio.create_subprocess_exec(
            "git",
            "status",
            "--porcelain",
            "--untracked-files=all",
            cwd=repo,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        status_output, _ = await status.communicate()
        if status.returncode != 0:
            return False
        changes = [line[3:] for line in status_output.decode().splitlines()]
        return not any(not path.startswith(".opencode/goals/") for path in changes)

    async def remove(self, repo: Path, worktree: Worktree) -> None:
        if worktree.branch == "current":
            return
        async with self._lock:
            if worktree.path.exists() and worktree.path.resolve() != repo.resolve():
                process = await asyncio.create_subprocess_exec(
                    "git",
                    "worktree",
                    "remove",
                    str(worktree.path),
                    cwd=repo,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await process.communicate()
                if process.returncode != 0:
                    raise RuntimeError(f"unable to remove worktree: {stderr.decode().strip()}")
            branch = await asyncio.create_subprocess_exec(
                "git",
                "branch",
                "-d",
                worktree.branch,
                cwd=repo,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await branch.communicate()
        if branch.returncode != 0:
            raise RuntimeError(f"unable to remove branch: {stderr.decode().strip()}")
