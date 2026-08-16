from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from master.config import VoiceConfig


class VoiceAdapter:
    """Isolated voice input adapter. Voice → text → standard input path."""

    def __init__(
        self,
        config: VoiceConfig,
        on_text: Callable[[str], Awaitable[None]],
    ) -> None:
        self._config = config
        self._on_text = on_text
        self._listening = False
        self._task: asyncio.Task | None = None

    @property
    def is_listening(self) -> bool:
        return self._listening

    async def start(self) -> None:
        if not self._config.enabled:
            return
        self._listening = True
        self._task = asyncio.create_task(self._capture_loop())

    async def stop(self) -> None:
        self._listening = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _capture_loop(self) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._config.command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert proc.stdout is not None
            while self._listening:
                line = await proc.stdout.readline()
                if not line:
                    break
                text = line.decode().strip()
                if text:
                    await self._on_text(text)
        except asyncio.CancelledError:
            pass
        except Exception:
            self._listening = False
