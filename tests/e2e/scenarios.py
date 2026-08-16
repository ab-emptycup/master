from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RepoSpec:
    files: dict[str, str]
    commits: list[str] | None = None


@dataclass(frozen=True, slots=True)
class InboxAnswer:
    task: str
    answers: dict[int, str | int]


@dataclass(frozen=True, slots=True)
class ScriptedResponse:
    pattern: str | None
    response: dict
    structured: dict | None = None

    def matches(self, prompt: str) -> bool:
        if self.pattern is None:
            return True
        return bool(re.search(self.pattern, prompt, re.IGNORECASE))


@dataclass(frozen=True, slots=True)
class CapturedRequest:
    method: str
    path: str
    body: dict | None
    session_id: str | None
    role: str | None
    timestamp: float


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    repos: dict[str, RepoSpec]
    config: dict
    inputs: list[str | InboxAnswer]
    responses: dict[str, list[ScriptedResponse]]
    assertions: list[Callable]
