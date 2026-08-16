from __future__ import annotations
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class RecordedPair:
    role: str
    prompt_hash: str
    request: dict
    response: dict


class Recorder:
    def __init__(self, path: Path):
        self._path = path

    def write(self, role: str, prompt_hash: str,
              request: dict, response: dict) -> None:
        line = json.dumps({
            "role": role,
            "prompt_hash": prompt_hash,
            "request": request,
            "response": response,
        })
        with open(self._path, "a") as f:
            f.write(line + "\n")

    def load(self) -> list[RecordedPair]:
        if not self._path.exists():
            return []
        pairs = []
        with open(self._path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                pairs.append(RecordedPair(
                    role=data["role"],
                    prompt_hash=data["prompt_hash"],
                    request=data["request"],
                    response=data["response"],
                ))
        return pairs

    @staticmethod
    def hash_prompt(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()[:16]
