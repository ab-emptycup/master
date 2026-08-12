from __future__ import annotations

import json
import os
from pathlib import Path

from master.core.models import RuntimeState


class StateStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "runtime.json"

    def load(self) -> RuntimeState:
        if not self.path.exists():
            return RuntimeState()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return RuntimeState.from_dict(data)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            corrupt = self.path.with_suffix(".corrupt.json")
            os.replace(self.path, corrupt)
            raise ValueError(f"invalid runtime state moved to {corrupt}: {exc}") from exc

    def save(self, state: RuntimeState) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, self.path)
