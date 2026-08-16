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


@dataclass(frozen=True, slots=True)
class WorktreeOwnership:
    valid: bool
    reason: str = ""


class WorktreeManager:
    def __init__(self, directory: Path, enabled: bool = True) -> None:
        self.directory = directory
        self.enabled = enabled
        self._lock = asyncio.Lock()

    async def resolve_base(self, repo: Path, configured: str | None = None) -> tuple[str, str]:
        if configured:
            base_ref = configured if configured.startswith("refs/") else f"refs/heads/{configured}"
        else:
            base_ref = (await self._git(repo, "symbolic-ref", "-q", "HEAD")).decode().strip()
            if not base_ref:
                raise RuntimeError(
                    f"base checkout {repo} is detached; configure projects.base_branch"
                )
        base_sha = (
            await self._git(repo, "rev-parse", "--verify", f"{base_ref}^{{commit}}")
        ).decode().strip()
        return base_ref, base_sha

    async def resolve_ref(self, repo: Path, ref: str) -> str:
        return (
            await self._git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
        ).decode().strip()

    async def create(
        self,
        project: str,
        repo: Path,
        task_id: str,
        index: int,
        base_sha: str | None = None,
        planned: Worktree | None = None,
    ) -> Worktree:
        if not self.enabled:
            return Worktree(repo, "current")
        if not await self.can_isolate(repo):
            raise RuntimeError(f"worktree isolation unavailable for {repo}")
        if base_sha is None:
            _, base_sha = await self.resolve_base(repo)
        worktree = planned or self.reserve(project, task_id, index)
        path = worktree.path
        branch = worktree.branch
        path.parent.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            await self._git(repo, "worktree", "add", "-b", branch, str(path), base_sha)
        return Worktree(path, branch)

    def reserve(self, project: str, task_id: str, index: int) -> Worktree:
        safe_project = re.sub(r"[^a-zA-Z0-9_-]+", "-", project)
        safe_task = re.sub(r"[^a-zA-Z0-9_-]+", "-", task_id)
        suffix = uuid4().hex[:6]
        return Worktree(
            self.directory / safe_project / safe_task / f"{index}-{suffix}",
            f"master/{safe_task}/{index}-{suffix}",
        )

    async def create_recovery(self, repo: Path, artifact_id: str, branch: str) -> Worktree:
        safe_artifact = re.sub(r"[^a-zA-Z0-9_-]+", "-", artifact_id)
        path = self.directory / "recovery" / safe_artifact
        path.parent.mkdir(parents=True, exist_ok=True)
        async with self._lock:
            await self._git(repo, "worktree", "add", str(path), branch)
        return Worktree(path, branch)

    async def can_isolate(self, repo: Path) -> bool:
        if not self.enabled:
            return False
        try:
            await self._git(repo, "rev-parse", "--verify", "HEAD")
            status = await self._git(
                repo,
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
                "--ignore-submodules=none",
            )
        except RuntimeError:
            return False
        changes = [line[3:] for line in status.decode(errors="replace").splitlines()]
        return not any(
            path != ".opencode/goals" and not path.startswith(".opencode/goals/")
            for path in changes
        )

    async def branch_exists(self, repo: Path, branch: str) -> bool:
        return await self._git_ok(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")

    async def head(self, worktree: Path) -> str:
        return (
            await self._git(worktree, "rev-parse", "--verify", "HEAD^{commit}")
        ).decode().strip()

    async def status(self, worktree: Path) -> bytes:
        return await self._git(
            worktree,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=none",
        )

    async def diff(self, worktree: Path, base_sha: str) -> str:
        output = await self._git(worktree, "diff", "--no-ext-diff", f"{base_sha}...HEAD")
        text = output.decode(errors="replace")
        limit = 100_000
        return text if len(text) <= limit else f"{text[:limit]}\n[diff truncated]"

    async def rebase(self, worktree: Path, base_sha: str) -> None:
        await self._git(worktree, "rebase", base_sha)

    async def rebase_in_progress(self, worktree: Path) -> bool:
        for name in ("rebase-merge", "rebase-apply"):
            path = (await self._git(worktree, "rev-parse", "--git-path", name)).decode().strip()
            if Path(path).exists():
                return True
        return False

    async def is_ancestor(self, repo: Path, ancestor: str, descendant: str) -> bool:
        return await self._git_ok(repo, "merge-base", "--is-ancestor", ancestor, descendant)

    async def fast_forward(
        self, repo: Path, base_ref: str, reviewed_base: str, reviewed_head: str
    ) -> None:
        checked_out = (await self._git(repo, "symbolic-ref", "-q", "HEAD")).decode().strip()
        if checked_out != base_ref:
            raise RuntimeError("configured base branch is not checked out")
        current_base = await self.resolve_ref(repo, base_ref)
        if current_base != reviewed_base:
            raise RuntimeError("base advanced; rebase and review are required")
        if not await self.is_ancestor(repo, current_base, reviewed_head):
            raise RuntimeError("reviewed worker head is not based on the current base")
        try:
            await self._git(repo, "merge", "--ff-only", reviewed_head)
        except RuntimeError as exc:
            if await self.resolve_ref(repo, base_ref) != current_base:
                raise RuntimeError("base advanced; rebase and review are required") from exc
            raise RuntimeError(f"fast-forward integration failed: {exc}") from exc

    async def merge_base(self, repo: Path, first: str, second: str) -> str:
        return (await self._git(repo, "merge-base", first, second)).decode().strip()

    async def validate(
        self,
        repo: Path,
        worktree: Worktree,
        expected_lock_id: str | None = None,
    ) -> WorktreeOwnership:
        try:
            worktree_path = worktree.path.resolve()
            worktree_path.relative_to(self.directory.resolve())
        except (FileNotFoundError, ValueError):
            return WorktreeOwnership(False, "worktree is outside the managed directory")
        rows = await self._worktree_rows(repo)
        row = next((item for item in rows if item.get("worktree") == str(worktree_path)), None)
        if row is None:
            return WorktreeOwnership(False, "worktree is not registered with the repository")
        if row.get("branch") != f"refs/heads/{worktree.branch}":
            return WorktreeOwnership(False, "worktree is checked out on a different branch")
        if not worktree_path.is_dir():
            return WorktreeOwnership(False, "worktree directory is missing")
        try:
            common = await self._common_dir(worktree_path)
            repository_common = await self._common_dir(repo)
        except RuntimeError as exc:
            return WorktreeOwnership(False, str(exc))
        expected = Path(expected_lock_id).resolve() if expected_lock_id else repository_common
        if common != repository_common or common != expected:
            return WorktreeOwnership(False, "worktree belongs to a different repository")
        return WorktreeOwnership(True)

    async def managed_for_branch(
        self, repo: Path, branch: str, expected_lock_id: str
    ) -> Worktree | None:
        rows = await self._worktree_rows(repo)
        for row in rows:
            if row.get("branch") != f"refs/heads/{branch}" or not row.get("worktree"):
                continue
            candidate = Worktree(Path(row["worktree"]), branch)
            ownership = await self.validate(repo, candidate, expected_lock_id)
            if ownership.valid:
                return candidate
        return None

    async def safe_remove(
        self,
        repo: Path,
        worktree: Worktree,
        base_sha: str,
        expected_lock_id: str,
    ) -> None:
        if worktree.branch == "current":
            return
        if not await self.branch_exists(repo, worktree.branch):
            return
        rows = await self._worktree_rows(repo)
        registered = next(
            (item for item in rows if item.get("branch") == f"refs/heads/{worktree.branch}"), None
        )
        if registered is not None:
            ownership = await self.validate(repo, worktree, expected_lock_id)
            if not ownership.valid:
                raise RuntimeError(f"refusing to remove unowned worktree: {ownership.reason}")
        head = await self.resolve_ref(repo, f"refs/heads/{worktree.branch}")
        if not await self.is_ancestor(repo, head, base_sha):
            raise RuntimeError(f"refusing to delete unmerged branch {worktree.branch}")
        async with self._lock:
            if registered is not None:
                await self._git(repo, "worktree", "remove", str(worktree.path))
            await self._git(repo, "branch", "-d", worktree.branch)

    async def remove(self, repo: Path, worktree: Worktree) -> None:
        if worktree.branch == "current":
            return
        async with self._lock:
            if worktree.path.exists() and worktree.path.resolve() != repo.resolve():
                await self._git(repo, "worktree", "remove", str(worktree.path))
            await self._git(repo, "branch", "-d", worktree.branch)

    async def _worktree_rows(self, repo: Path) -> list[dict[str, str]]:
        output = (await self._git(repo, "worktree", "list", "--porcelain")).decode(
            errors="replace"
        )
        rows: list[dict[str, str]] = []
        row: dict[str, str] = {}
        for line in output.splitlines():
            if not line:
                if row:
                    rows.append(row)
                    row = {}
                continue
            key, _, value = line.partition(" ")
            row[key] = value
        if row:
            rows.append(row)
        return rows

    async def _common_dir(self, repo: Path) -> Path:
        raw = (await self._git(repo, "rev-parse", "--git-common-dir")).decode().strip()
        path = Path(raw)
        return path.resolve() if path.is_absolute() else (repo / path).resolve()

    async def _git_ok(self, repository: Path, *arguments: str) -> bool:
        process = await asyncio.create_subprocess_exec(
            "git",
            *arguments,
            cwd=repository,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await process.communicate()
        return process.returncode == 0

    async def _git(self, repository: Path, *arguments: str) -> bytes:
        process = await asyncio.create_subprocess_exec(
            "git",
            *arguments,
            cwd=repository,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            detail = stderr.decode().strip() or stdout.decode().strip()
            raise RuntimeError(detail or f"git {' '.join(arguments)} failed")
        return stdout
