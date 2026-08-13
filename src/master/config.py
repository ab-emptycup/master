from __future__ import annotations

import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    name: str
    path: Path
    aliases: tuple[str, ...] = ()
    max_workers: int = 4


@dataclass(frozen=True, slots=True)
class VoiceConfig:
    enabled: bool = False
    command: tuple[str, ...] = ("whisper-stream",)
    silence_seconds: float = 3.0
    incomplete_silence_seconds: float = 12.0
    clarification_timeout: float = 60.0
    vad_threshold: float = 0.6


@dataclass(frozen=True, slots=True)
class MasterConfig:
    root: Path
    data_dir: Path
    projects: tuple[ProjectConfig, ...]
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    batch_window: float = 0.25
    backlog_poll_interval: float = 2.0
    idle_timeout: float = 900.0
    max_total_workers: int = 6
    notification_history: int = 500
    auto_restart: bool = True
    use_worktrees: bool = True
    opencode_command: str = "opencode"
    routing_timeout: float = 15.0
    routing_confidence: float = 0.5

    @classmethod
    def load(cls, path: Path) -> MasterConfig:
        path = path.expanduser().resolve()
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        base = path.parent
        settings: dict[str, Any] = raw.get("master", {})
        project_rows = raw.get("projects", [])
        if not project_rows:
            raise ValueError("master.toml must define at least one [[projects]] entry")

        projects = tuple(
            ProjectConfig(
                name=str(row["name"]),
                path=(base / str(row["path"])).resolve(),
                aliases=tuple(str(alias) for alias in row.get("aliases", [])),
                max_workers=max(1, int(row.get("max_workers", 4))),
            )
            for row in project_rows
        )
        names = [project.name for project in projects]
        if len(names) != len(set(names)):
            raise ValueError("project names must be unique")
        missing = [str(project.path) for project in projects if not project.path.is_dir()]
        if missing:
            raise ValueError(f"project paths do not exist: {', '.join(missing)}")

        voice_row = raw.get("voice", {})
        voice = VoiceConfig(
            enabled=bool(voice_row.get("enabled", False)),
            command=tuple(str(part) for part in voice_row.get("command", ["whisper-stream"])),
            silence_seconds=max(0.01, float(voice_row.get("silence_seconds", 3.0))),
            incomplete_silence_seconds=max(
                0.01, float(voice_row.get("incomplete_silence_seconds", 12.0))
            ),
            clarification_timeout=max(
                0.01, float(voice_row.get("clarification_timeout", 60.0))
            ),
            vad_threshold=min(1.0, max(0.0, float(voice_row.get("vad_threshold", 0.6)))),
        )
        data_dir = (base / str(settings.get("data_dir", "data"))).resolve()
        return cls(
            root=base,
            data_dir=data_dir,
            projects=projects,
            voice=voice,
            batch_window=max(0.0, float(settings.get("batch_window", 0.25))),
            backlog_poll_interval=max(0.1, float(settings.get("backlog_poll_interval", 2.0))),
            idle_timeout=max(1.0, float(settings.get("idle_timeout", 900.0))),
            max_total_workers=max(1, int(settings.get("max_total_workers", 6))),
            notification_history=max(10, int(settings.get("notification_history", 500))),
            auto_restart=bool(settings.get("auto_restart", True)),
            use_worktrees=bool(settings.get("use_worktrees", True)),
            opencode_command=str(settings.get("opencode_command", "opencode")),
            routing_timeout=max(1.0, float(settings.get("routing_timeout", 15.0))),
            routing_confidence=min(1.0, max(0.0, float(settings.get("routing_confidence", 0.5)))),
        )

    def project(self, name: str) -> ProjectConfig:
        normalized = name.casefold()
        for project in self.projects:
            if normalized in {
                project.name.casefold(),
                *(alias.casefold() for alias in project.aliases),
            }:
                return project
        raise KeyError(name)

    def validate_runtime(self) -> list[str]:
        errors: list[str] = []
        if shutil.which(self.opencode_command) is None:
            errors.append(f"OpenCode executable not found: {self.opencode_command}")
        if self.voice.enabled and shutil.which(self.voice.command[0]) is None:
            errors.append(f"voice executable not found: {self.voice.command[0]}")
        return errors
