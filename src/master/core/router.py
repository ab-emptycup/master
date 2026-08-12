from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from master.config import ProjectConfig


class RouteKind(StrEnum):
    META = "meta"
    PROJECT = "project"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True, slots=True)
class Route:
    kind: RouteKind
    text: str
    project: str | None = None
    is_correction: bool = False
    is_new_task: bool = False


class InputRouter:
    META_PHRASES = (
        "the system",
        "notifications",
        "too much",
        "too often",
        "orchestrator",
        "stop everything",
    )
    CORRECTION_PHRASES = ("no,", "don't", "do not", "instead", "wrong", "correction")
    TASK_PHRASES = ("fix ", "add ", "implement ", "investigate ", "update ", "remove ")

    def __init__(self, projects: tuple[ProjectConfig, ...]) -> None:
        self.projects = projects

    def route(self, text: str, last_project: str | None = None) -> Route:
        stripped = text.strip()
        lowered = stripped.casefold()
        correction = any(phrase in lowered for phrase in self.CORRECTION_PHRASES)
        new_task = any(
            lowered.startswith(phrase) or f" {phrase}" in lowered for phrase in self.TASK_PHRASES
        )

        explicit = self._explicit_project(lowered)
        if explicit is not None:
            return Route(RouteKind.PROJECT, stripped, explicit.name, correction, new_task)
        if any(phrase in lowered for phrase in self.META_PHRASES):
            return Route(RouteKind.META, stripped, None, correction, new_task)
        if last_project is not None:
            return Route(RouteKind.PROJECT, stripped, last_project, correction, new_task)
        if len(self.projects) == 1:
            return Route(RouteKind.PROJECT, stripped, self.projects[0].name, correction, new_task)
        return Route(RouteKind.AMBIGUOUS, stripped, None, correction, new_task)

    def _explicit_project(self, text: str) -> ProjectConfig | None:
        for project in self.projects:
            for name in (project.name, *project.aliases):
                if re.search(rf"(?<![\w-]){re.escape(name.casefold())}(?![\w-])", text):
                    return project
        return None
