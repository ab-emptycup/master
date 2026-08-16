from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path


class SourceWatcher:
    def __init__(self, directory: Path, interval: float = 1.0) -> None:
        self.directory = directory
        self.interval = interval
        self._baseline = self._snapshot()

    def _snapshot(self) -> dict[str, tuple[int, int]]:
        snapshot: dict[str, tuple[int, int]] = {}
        try:
            paths = self.directory.rglob("*.py")
            for path in paths:
                try:
                    stat = path.stat()
                    is_file = path.is_file()
                except OSError:
                    continue
                if is_file:
                    snapshot[path.relative_to(self.directory).as_posix()] = (
                        stat.st_mtime_ns,
                        stat.st_size,
                    )
        except OSError:
            pass
        return snapshot

    async def watch(
        self, on_change: Callable[[tuple[str, ...]], Awaitable[None]]
    ) -> None:
        while True:
            await asyncio.sleep(self.interval)
            current = self._snapshot()
            if current == self._baseline:
                continue
            changed_paths = tuple(
                sorted(
                    path
                    for path in self._baseline.keys() | current.keys()
                    if self._baseline.get(path) != current.get(path)
                )
            )
            self._baseline = current
            await on_change(changed_paths)
