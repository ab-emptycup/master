from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from master.db.store import Store
from master.events.bus import EventBus
from master.events.types import EventType


@dataclass(frozen=True, slots=True)
class RebaseResult:
    success: bool
    conflicts: list[str]


async def run_git(*args: str, cwd: Path | None = None) -> str:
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


class WorktreeManager:
    def __init__(self, store: Store, bus: EventBus, master_root: Path | None = None) -> None:
        self._store = store
        self._bus = bus
        self._lock = asyncio.Lock()
        self._master_root = master_root

    def branch_name(self, task_id: str, worker_index: int) -> str:
        return f"m/{task_id}/{worker_index}"

    def worktree_path(
        self, project_path: Path, task_id: str, project_name: str | None = None,
    ) -> Path:
        if self._master_root and project_name:
            return self._master_root / "projects" / project_name / task_id
        return project_path.parent / task_id

    async def create(
        self,
        project_path: Path,
        task_id: str,
        base_ref: str = "HEAD",
        project_name: str | None = None,
        cli: str | None = None,
        bootstrap: str | None = None,
    ) -> Path:
        wt_path = self.worktree_path(project_path, task_id, project_name)
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        branch = self.branch_name(task_id, 0)

        # Prefer project CLI with --at to control worktree location
        if cli:
            cli_bin = project_path / ".venv" / "bin" / cli
            if cli_bin.exists():
                async with self._lock:
                    await self._run_shell(
                        f"{cli_bin} worktree create {task_id}"
                        f" --at {wt_path} --from {base_ref}",
                        cwd=project_path, task_id=task_id,
                    )
                return wt_path

        # Fallback: plain git worktree + bootstrap
        async with self._lock:
            await run_git(
                "worktree", "add", "-b", branch, str(wt_path), base_ref,
                cwd=project_path,
            )
        if bootstrap:
            await self._run_shell(bootstrap, cwd=wt_path, task_id=task_id)
        return wt_path

    async def _run_shell(
        self, cmd: str, *, cwd: Path, task_id: str | None = None,
    ) -> bool:
        proc = await asyncio.create_subprocess_shell(
            cmd, cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            msg = stderr.decode().strip()[:200]
            await self._bus.emit(
                EventType.ROUTE_FAILED, task_id=task_id,
                data={"reason": f"bootstrap failed: {msg}"},
            )
            return False
        return True

    async def exists(self, task_id: str) -> bool:
        row = await self._store.fetch_one(
            "SELECT worktree_path FROM tasks WHERE id = ?", (task_id,),
        )
        if not row or not row["worktree_path"]:
            return False
        return Path(row["worktree_path"]).exists()

    async def cleanup(self, task_id: str, project_path: Path | None = None, worktree_path: Path | None = None) -> None:
        if worktree_path is None:
            row = await self._store.fetch_one(
                "SELECT worktree_path FROM tasks WHERE id = ?", (task_id,),
            )
            if not row or not row["worktree_path"]:
                return
            worktree_path = Path(row["worktree_path"])
        cwd = project_path or worktree_path.parent
        if worktree_path.exists():
            async with self._lock:
                await run_git("worktree", "remove", str(worktree_path), "--force", cwd=cwd)
        # Delete task branches
        async with self._lock:
            try:
                branches_output = await run_git(
                    "branch", "--list", f"m/{task_id}/*", cwd=cwd,
                )
                for branch in branches_output.strip().splitlines():
                    branch = branch.strip().lstrip("* ")
                    if branch:
                        try:
                            await run_git("branch", "-D", branch, cwd=cwd)
                        except RuntimeError:
                            pass
            except RuntimeError:
                pass
        await self._bus.emit(EventType.CLEANUP_COMPLETE, task_id=task_id)

    async def _detect_parent_branch(self, project_path: Path) -> str:
        return await run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=project_path)

    async def rebase(self, worktree_path: Path, task_id: str, onto: str = "HEAD") -> RebaseResult:
        await self._bus.emit(EventType.REBASE_STARTED, task_id=task_id)
        try:
            await run_git("rebase", onto, cwd=worktree_path)
            return RebaseResult(success=True, conflicts=[])
        except RuntimeError as exc:
            try:
                await run_git("rebase", "--abort", cwd=worktree_path)
            except RuntimeError:
                pass
            await self._bus.emit(
                EventType.REBASE_CONFLICT, task_id=task_id,
                data={"error": str(exc)},
            )
            return RebaseResult(success=False, conflicts=[str(exc)])

    async def resolve_worktree(self, project_path: Path, branch: str) -> Path | None:
        output = await run_git("worktree", "list", "--porcelain", cwd=project_path)
        target = f"refs/heads/{branch}"
        current_path: Path | None = None
        for line in output.splitlines():
            if line.startswith("worktree "):
                current_path = Path(line.split(" ", 1)[1])
            elif line.startswith("branch ") and current_path is not None:
                if line.split(" ", 1)[1] == target:
                    return current_path
                current_path = None
        return None

    async def discover_branches(self, project_path: Path) -> list[str]:
        output = await run_git("worktree", "list", "--porcelain", cwd=project_path)
        parent = project_path.parent
        branches: list[str] = []
        current_path: Path | None = None
        for line in output.splitlines():
            if line.startswith("worktree "):
                current_path = Path(line.split(" ", 1)[1])
            elif line.startswith("branch ") and current_path is not None:
                if current_path.parent == parent:
                    ref = line.split(" ", 1)[1]
                    if ref.startswith("refs/heads/"):
                        branches.append(ref[len("refs/heads/"):])
                current_path = None
        return branches

    async def fast_forward(self, project_path: Path, worktree_path: Path, task_id: str) -> list[str]:
        branch = await run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=worktree_path)
        parent = await self._detect_parent_branch(project_path)
        diff_output = await run_git(
            "diff", "--name-only", f"{parent}...HEAD", cwd=worktree_path,
        )
        changed = [f for f in diff_output.split("\n") if f.strip()]
        await run_git("merge", "--ff-only", branch, cwd=project_path)
        await self._bus.emit(
            EventType.MERGE_COMPLETE, task_id=task_id,
            data={"files": changed, "count": len(changed)},
        )
        return changed
