from __future__ import annotations

import asyncio
from dataclasses import dataclass

from master.core.models import InputSource


@dataclass(frozen=True, slots=True)
class InputEnvelope:
    text: str
    source: InputSource = InputSource.TYPED


class InputQueue:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[InputEnvelope] = asyncio.Queue()

    async def put(self, text: str, source: InputSource = InputSource.TYPED) -> None:
        text = text.strip()
        if text:
            await self._queue.put(InputEnvelope(text, source))

    async def get(self) -> str:
        return (await self._queue.get()).text

    async def get_envelope(self) -> InputEnvelope:
        return await self._queue.get()
