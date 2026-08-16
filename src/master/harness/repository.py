from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class RepositoryIdentity:
    checkout_id: str
    lock_id: str
    root_path: Path
    common_dir: Path
    is_git: bool = True


@dataclass(frozen=True, slots=True)
class RepositorySnapshot:
    path: Path
    relative_path: str
    identity: RepositoryIdentity
    status: bytes

    @property
    def dirty(self) -> bool:
        return bool(self.status)


@dataclass(frozen=True, slots=True)
class RepositoryInspection:
    identity: RepositoryIdentity
    repositories: tuple[RepositorySnapshot, ...]
    dirty_fingerprint: str
    unregistered_nested: tuple[str, ...] = ()

    @property
    def dirty(self) -> bool:
        return any(repository.dirty for repository in self.repositories)

    @property
    def participant_lock_ids(self) -> tuple[str, ...]:
        return tuple(sorted({repository.identity.lock_id for repository in self.repositories}))

    def inventory(self) -> list[dict[str, object]]:
        return [
            {
                "path": str(repository.path),
                "relative_path": repository.relative_path,
                "lock_id": repository.identity.lock_id,
                "status": repository.status.decode("utf-8", errors="replace"),
            }
            for repository in self.repositories
        ]


class RepositoryInspector:
    async def inspect(self, path: Path) -> RepositoryInspection:
        return await asyncio.to_thread(self.inspect_sync, path)

    def identity(self, path: Path) -> RepositoryIdentity:
        resolved = path.resolve()
        top = self._git(resolved, "rev-parse", "--show-toplevel")
        if top.returncode != 0:
            fallback = resolved
            return RepositoryIdentity(
                str(fallback), str(fallback / ".git"), fallback, fallback / ".git", False
            )
        root = Path(top.stdout.decode().strip()).resolve()
        common = self._git(root, "rev-parse", "--git-common-dir")
        if common.returncode != 0:
            raise RuntimeError(common.stderr.decode().strip() or f"unable to inspect {root}")
        common_path = Path(common.stdout.decode().strip())
        if not common_path.is_absolute():
            common_path = (root / common_path).resolve()
        else:
            common_path = common_path.resolve()
        return RepositoryIdentity(str(root), str(common_path), root, common_path)

    def inspect_sync(self, path: Path) -> RepositoryInspection:
        identity = self.identity(path)
        if not identity.is_git:
            return RepositoryInspection(identity, (), hashlib.sha256(b"").hexdigest())

        roots = self._registered_repositories(identity.root_path)
        snapshots: list[RepositorySnapshot] = []
        digest = hashlib.sha256()
        for repository in roots:
            repository_identity = self.identity(repository)
            raw = self._status(repository)
            relative = self._relative(identity.root_path, repository)
            snapshots.append(
                RepositorySnapshot(repository, relative, repository_identity, raw)
            )
            digest.update(str(repository.resolve()).encode())
            digest.update(b"\0")
            digest.update(raw)
            digest.update(b"\0")
        registered = {repository.resolve() for repository in roots}
        nested = self._unregistered_nested(identity.root_path, registered)
        return RepositoryInspection(identity, tuple(snapshots), digest.hexdigest(), nested)

    def head(self, path: Path) -> tuple[str | None, str | None]:
        identity = self.identity(path)
        if not identity.is_git:
            return None, None
        branch_result = self._git(identity.root_path, "symbolic-ref", "--short", "-q", "HEAD")
        head_result = self._git(identity.root_path, "rev-parse", "HEAD")
        branch = (
            branch_result.stdout.decode().strip() if branch_result.returncode == 0 else None
        )
        head = head_result.stdout.decode().strip() if head_result.returncode == 0 else None
        return branch or None, head or None

    def _registered_repositories(self, root: Path) -> list[Path]:
        repositories = [root.resolve()]
        queue = [root.resolve()]
        while queue:
            parent = queue.pop(0)
            config = parent / ".gitmodules"
            if not config.is_file():
                continue
            result = subprocess.run(
                ["git", "config", "--file", str(config), "--get-regexp", "path"],
                cwd=parent,
                capture_output=True,
                check=False,
            )
            if result.returncode not in {0, 1}:
                raise RuntimeError(result.stderr.decode().strip() or "unable to inspect submodules")
            for line in result.stdout.decode(errors="replace").splitlines():
                _, separator, value = line.partition(" ")
                if not separator or not value:
                    continue
                candidate = (parent / value).resolve()
                if candidate in repositories or self._git(
                    candidate, "rev-parse", "--show-toplevel"
                ).returncode != 0:
                    continue
                repositories.append(candidate)
                queue.append(candidate)
        return sorted(repositories, key=lambda item: (len(item.parts), str(item)))

    def _status(self, repository: Path) -> bytes:
        result = self._git(
            repository,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignore-submodules=none",
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.decode().strip() or f"unable to inspect {repository}")
        entries = []
        for entry in result.stdout.split(b"\0"):
            if not entry:
                continue
            path = entry[3:] if len(entry) >= 4 and entry[2:3] == b" " else entry
            normalized = path.replace(b"\\", b"/")
            if normalized == b".opencode/goals" or normalized.startswith(b".opencode/goals/"):
                continue
            entries.append(entry)
        return b"\0".join(entries) + (b"\0" if entries else b"")

    @staticmethod
    def _unregistered_nested(root: Path, registered: set[Path]) -> tuple[str, ...]:
        nested: list[str] = []
        for current, directories, _ in os.walk(root):
            current_path = Path(current).resolve()
            if current_path != root and current_path in registered:
                directories[:] = []
                continue
            directories[:] = [item for item in directories if item != ".git"]
            if current_path == root:
                continue
            if (current_path / ".git").exists():
                nested.append(RepositoryInspector._relative(root, current_path))
                directories[:] = []
        return tuple(sorted(nested))

    @staticmethod
    def _relative(root: Path, path: Path) -> str:
        try:
            relative = path.resolve().relative_to(root.resolve())
        except ValueError:
            return str(path.resolve())
        value = str(relative)
        return "." if value == "." else value

    @staticmethod
    def _git(path: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", *arguments], cwd=path, capture_output=True, check=False
        )


class RepositoryCoordinator:
    def __init__(self, inspector: RepositoryInspector | None = None) -> None:
        self.inspector = inspector or RepositoryInspector()
        self._locks: dict[str, asyncio.Lock] = {}
        self._active_leases = 0
        self._checkpoint = asyncio.Event()
        self._checkpoint.set()
        self._lease_admission = asyncio.Lock()
        self._restart_frozen = False

    def identity(self, path: Path) -> RepositoryIdentity:
        return self.inspector.identity(path)

    async def inspect(self, path: Path) -> RepositoryInspection:
        return await self.inspector.inspect(path)

    def local_lock(self, lock_id: str) -> asyncio.Lock:
        return self._locks.setdefault(lock_id, asyncio.Lock())

    @property
    def has_active_leases(self) -> bool:
        return self._active_leases > 0 or any(lock.locked() for lock in self._locks.values())

    async def wait_for_checkpoint(self) -> None:
        while self.has_active_leases:
            if self._active_leases:
                await self._checkpoint.wait()
            else:
                await asyncio.sleep(0.05)

    async def freeze_at_checkpoint(self) -> None:
        async with self._lease_admission:
            await self.wait_for_checkpoint()
            self._restart_frozen = True

    @asynccontextmanager
    async def lease(self, lock_ids: tuple[str, ...]) -> AsyncIterator[None]:
        ordered = tuple(sorted(set(lock_ids)))
        local_locks = [self.local_lock(lock_id) for lock_id in ordered]
        acquired_local_locks: list[asyncio.Lock] = []
        files: list[object] = []
        async with self._lease_admission:
            if self._restart_frozen:
                raise RuntimeError("repository actions are frozen for process replacement")
            self._active_leases += 1
            self._checkpoint.clear()
        try:
            for lock in local_locks:
                await lock.acquire()
                acquired_local_locks.append(lock)
            for lock_id in ordered:
                common_dir = Path(lock_id)
                common_dir.mkdir(parents=True, exist_ok=True)
                stream = (common_dir / "master.lock").open("a+b")
                await asyncio.to_thread(fcntl.flock, stream.fileno(), fcntl.LOCK_EX)
                files.append(stream)
            yield
        finally:
            for stream in reversed(files):
                await asyncio.to_thread(fcntl.flock, stream.fileno(), fcntl.LOCK_UN)
                stream.close()
            for lock in reversed(acquired_local_locks):
                lock.release()
            self._active_leases -= 1
            if self._active_leases == 0:
                self._checkpoint.set()

    async def git(self, repository: Path, *arguments: str) -> bytes:
        process = await asyncio.create_subprocess_exec(
            "git",
            *arguments,
            cwd=repository,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode != 0:
            raise RuntimeError(stderr.decode().strip() or f"git {' '.join(arguments)} failed")
        return stdout
