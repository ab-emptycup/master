from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from master.core.models import InputSource


@dataclass(frozen=True, slots=True)
class InputEnvelope:
    text: str
    source: InputSource = InputSource.TYPED
    id: str = ""
    reply_reference: dict[str, Any] | None = None

    @property
    def input_id(self) -> str:
        return self.id


class InputQueue:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[InputEnvelope] = asyncio.Queue()

    async def put(
        self,
        text: str,
        source: InputSource = InputSource.TYPED,
        input_id: str | None = None,
        reply_reference: dict[str, Any] | None = None,
    ) -> None:
        text = text.strip()
        if text:
            identifier = input_id or f"interactive-{source.value}-{uuid4().hex}"
            await self._queue.put(InputEnvelope(text, source, identifier, reply_reference))

    async def get(self) -> str:
        return (await self._queue.get()).text

    async def get_envelope(self) -> InputEnvelope:
        return await self._queue.get()
