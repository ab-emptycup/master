from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path


class SourceWatcher:
    def __init__(self, directory: Path, interval: float = 1.0) -> None:
        self.directory = directory
        self.interval = interval
        self._baseline = self._snapshot()

    def _snapshot(self) -> dict[Path, int]:
        return {
            path: path.stat().st_mtime_ns for path in self.directory.rglob("*.py") if path.is_file()
        }

    async def watch(self, before_restart: Callable[[], Awaitable[None]]) -> None:
        while True:
            await asyncio.sleep(self.interval)
            current = self._snapshot()
            if current != self._baseline:
                await before_restart()
                os.execv(sys.executable, [sys.executable, *sys.argv])
