from __future__ import annotations

from pathlib import Path

from master.core.models import SessionRole, now_iso


class PreferenceStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def path_for(self, project: str, role: SessionRole | str) -> Path:
        role_name = role.value if isinstance(role, SessionRole) else role
        return self.directory / project / f"{role_name}.md"

    def load(self, project: str, role: SessionRole | str) -> str:
        path = self.path_for(project, role)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def record(
        self,
        project: str,
        role: SessionRole | str,
        preference: str,
        category: str = "correction",
    ) -> None:
        path = self.path_for(project, role)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            role_name = role.value if isinstance(role, SessionRole) else role
            path.write_text(f"# {project} {role_name} preferences\n\n", encoding="utf-8")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"- {now_iso()} [{category}] {preference.strip()}\n")

    def prompt(self, project: str, role: SessionRole | str) -> str:
        content = self.load(project, role).strip()
        if not content:
            return ""
        return f"\nProject-scoped learned preferences:\n{content}\n"
