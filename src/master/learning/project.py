from __future__ import annotations

from master.core.models import SessionRole
from master.learning.preferences import PreferenceStore


class ProjectLearner:
    def __init__(self, preferences: PreferenceStore) -> None:
        self.preferences = preferences

    def record(self, project: str, text: str, category: str = "correction") -> SessionRole | str:
        lowered = text.casefold()
        role: SessionRole | str = SessionRole.MANAGER
        if "worker" in lowered or "implementation" in lowered:
            role = SessionRole.WORKER
        elif "plan" in lowered or "decompos" in lowered:
            role = "planner"
        self.preferences.record(project, role, text, category)
        return role
