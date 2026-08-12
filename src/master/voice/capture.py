from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator

TIMESTAMP_PREFIX = re.compile(
    r"^\s*\[\d{2}:\d{2}:\d{2}(?:\.\d+)?\s*-->\s*"
    r"\d{2}:\d{2}:\d{2}(?:\.\d+)?]\s*"
)
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
NO_SPEECH = re.compile(
    r"^[\[(]?\s*(?:blank[ _-]?audio|silence|no speech|inaudible|noise|music)\s*[\])]?[.!?]*$",
    re.IGNORECASE,
)


class VoiceCapture:
    def __init__(self, command: tuple[str, ...]) -> None:
        if not command:
            raise ValueError("voice command cannot be empty")
        self.command = command
        self.process: asyncio.subprocess.Process | None = None
        self._last_text: str | None = None
        self._last_text_at = 0.0

    async def lines(self) -> AsyncIterator[str]:
        self.process = await asyncio.create_subprocess_exec(
            *self.command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert self.process.stdout is not None
        while raw := await self.process.stdout.readline():
            text = normalize_transcript(raw.decode(errors="replace"))
            if text and not self._is_duplicate(text):
                yield text
        code = await self.process.wait()
        if code != 0:
            raise RuntimeError(f"voice process exited with status {code}")

    async def stop(self) -> None:
        if self.process is None or self.process.returncode is not None:
            return
        self.process.terminate()
        try:
            await asyncio.wait_for(self.process.wait(), 2)
        except TimeoutError:
            self.process.kill()
            await self.process.wait()

    def _is_duplicate(self, text: str) -> bool:
        now = asyncio.get_running_loop().time()
        same_text = text.casefold() == (self._last_text or "").casefold()
        duplicate = same_text and now - self._last_text_at < 2
        self._last_text = text
        self._last_text_at = now
        return duplicate


def normalize_transcript(raw: str) -> str | None:
    text = ANSI_ESCAPE.sub("", raw)
    text = TIMESTAMP_PREFIX.sub("", text).strip()
    if not text or NO_SPEECH.fullmatch(text):
        return None
    if not any(character.isalnum() for character in text):
        return None
    return text
