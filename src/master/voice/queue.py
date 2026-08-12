from __future__ import annotations

import asyncio


class InputQueue:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[str] = asyncio.Queue()

    async def put(self, text: str) -> None:
        text = text.strip()
        if text:
            await self._queue.put(text)

    async def get(self) -> str:
        return await self._queue.get()
