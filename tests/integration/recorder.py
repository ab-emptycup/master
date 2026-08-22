"""Transport-level recording and replay for adapter LLM calls."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Awaitable, Callable


class TransportRecorder:
    """Record or replay LLM transport calls."""

    def __init__(self, mode: str, recordings_dir: Path, test_name: str):
        self.mode = mode  # "live", "record", "replay"
        self.recordings_dir = recordings_dir
        self.test_name = test_name
        self._entries: list[dict[str, Any]] = []
        self._replay_index = 0

    @property
    def recording_path(self) -> Path:
        return self.recordings_dir / f"{self.test_name}.jsonl"

    async def intercept(
        self,
        request: Any,
        real_call: Callable[..., Awaitable[Any]],
    ) -> Any:
        if self.mode == "live":
            return await real_call(request)

        if self.mode == "record":
            response = await real_call(request)
            self._entries.append({
                "request": str(request),
                "request_hash": self._hash(request),
                "response": response,
            })
            return response

        # replay
        if self._replay_index >= len(self._entries):
            raise IndexError(
                f"Replay exhausted: {self._replay_index} calls recorded, "
                f"but more were requested"
            )
        entry = self._entries[self._replay_index]
        self._replay_index += 1
        return entry["response"]

    def save(self) -> None:
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        with open(self.recording_path, "w") as f:
            for entry in self._entries:
                f.write(json.dumps(entry) + "\n")

    def load(self) -> None:
        if not self.recording_path.exists():
            raise FileNotFoundError(
                f"No recording found at {self.recording_path}"
            )
        self._entries = []
        with open(self.recording_path) as f:
            for line in f:
                line = line.strip()
                if line:
                    self._entries.append(json.loads(line))
        self._replay_index = 0

    @staticmethod
    def _hash(request: Any) -> str:
        return hashlib.sha256(str(request).encode()).hexdigest()[:16]
