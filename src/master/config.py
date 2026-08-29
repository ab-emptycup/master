from __future__ import annotations

import shutil
import subprocess as _subprocess
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from master.eagle.config import (
    EAGLE_DEFAULT_ARTIFACT_RETENTION_DAYS,
    EAGLE_DEFAULT_MAX_REQUEST_BYTES,
    EAGLE_DEFAULT_PORT,
    EagleConfig,
)

MIN_OPENCODE_VERSION = (1, 18, 16)
MASTER_COMPACTION_CONFIG: dict[str, object] = {
    "auto": True,
    "prune": True,
    "tail_turns": 12,
    "preserve_recent_tokens": 16_000,
    "reserved": 12_000,
}


def _find_console_scripts(project_path: Path) -> list[str]:
    """Extract CLI entry point names from pyproject.toml or setup.py."""
    names: list[str] = []
    # pyproject.toml: [project.scripts] section
    pyproject = project_path / "pyproject.toml"
    if pyproject.exists():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            scripts = data.get("project", {}).get("scripts", {})
            names.extend(scripts.keys())
        except Exception:
            pass
    # setup.py: console_scripts in entry_points (simple regex)
    setup_py = project_path / "setup.py"
    if setup_py.exists():
        import re
        try:
            text = setup_py.read_text(encoding="utf-8")
            # Match "name=module:func" patterns inside console_scripts
            for m in re.finditer(r'"(\w+)\s*=\s*[\w.]+:\w+"', text):
                name = m.group(1)
                if name not in names:
                    names.append(name)
        except Exception:
            pass
    # Also check cli/ subdirectory for its own setup.py
    cli_setup = project_path / "cli" / "setup.py"
    if cli_setup.exists():
        import re
        try:
            text = cli_setup.read_text(encoding="utf-8")
            for m in re.finditer(r'"(\w+)\s*=\s*[\w.]+:\w+"', text):
                name = m.group(1)
                if name not in names:
                    names.append(name)
        except Exception:
            pass
    return names


def detect_project_cli(project_path: Path) -> str | None:
    """Find a project CLI that supports 'worktree create'."""
    venv_bin = project_path / ".venv" / "bin"
    if not venv_bin.is_dir():
        return None
    for name in _find_console_scripts(project_path):
        cli_bin = venv_bin / name
        if not cli_bin.exists():
            continue
        try:
            result = _subprocess.run(
                [str(cli_bin), "worktree", "create", "--help"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode == 0:
                return name
        except Exception:
            continue
    return None


def detect_bootstrap(project_path: Path) -> str | None:
    """Auto-detect a bootstrap command from project structure.

    Fallback when no project CLI with 'worktree create --at' is available.
    """
    parts: list[str] = []
    has_pyproject = (project_path / "pyproject.toml").exists()
    has_setup_py = (project_path / "setup.py").exists()
    has_requirements = (project_path / "requirements.txt").exists()
    if has_pyproject or has_setup_py or has_requirements:
        parts.append("python -m venv .venv")
        if has_pyproject:
            parts.append(
                ".venv/bin/pip install -e '.[dev]' 2>/dev/null"
                " || .venv/bin/pip install -e ."
            )
        elif has_setup_py:
            parts.append(".venv/bin/pip install -e .")
        if has_requirements:
            parts.append(".venv/bin/pip install -r requirements.txt")
    if (project_path / "package.json").exists():
        parts.append("npm install")
    return " && ".join(parts) if parts else None


@dataclass(frozen=True, slots=True)
class ProjectConfig:
    name: str
    path: Path
    aliases: tuple[str, ...] = ()
    max_workers: int = 4
    cli: str | None = None
    bootstrap: str | None = None
    branches: tuple[str, ...] = ()
    default_branch: str | None = None


@dataclass(frozen=True, slots=True)
class VoiceConfig:
    enabled: bool = False
    command: tuple[str, ...] = ("whisper-stream",)
    silence_seconds: float = 3.0
    incomplete_silence_seconds: float = 12.0
    clarification_timeout: float = 60.0
    vad_threshold: float = 0.6
    explicit_send: bool = False


VALID_BACKENDS = frozenset({"acp", "openai-agents", "claude", "anthropic-api"})


@dataclass(frozen=True, slots=True)
class BackendConfig:
    router: str = "claude"
    planner: str = "claude"
    worker: str = "claude"
    researcher: str = "claude"

    _ROLE_TO_FIELD = {"master": "router"}

    def for_role(self, role: str) -> str:
        field = self._ROLE_TO_FIELD.get(role, role)
        return getattr(self, field, "acp")


@dataclass(frozen=True, slots=True)
class LayoutConfig:
    left_width: str = "1fr"
    right_width: str = "1fr"
    queue_height: str = "2fr"
    stream_height: str = "3fr"


@dataclass(frozen=True, slots=True)
class ModelConfig:
    router: str | None = None
    manager: str | None = None
    planner: str | None = None
    worker: str | None = None
    reviewer: str | None = None
    integrator: str | None = None
    researcher: str | None = None


@dataclass(frozen=True, slots=True)
class MasterConfig:
    root: Path
    data_dir: Path
    projects: tuple[ProjectConfig, ...]
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    models: ModelConfig = field(default_factory=ModelConfig)
    layout: LayoutConfig = field(default_factory=LayoutConfig)
    backends: BackendConfig = field(default_factory=BackendConfig)
    eagle: EagleConfig = field(default_factory=EagleConfig)
    batch_window: float = 0.25
    backlog_poll_interval: float = 2.0
    idle_timeout: float = 900.0
    max_total_workers: int = 12
    notification_history: int = 500
    auto_restart: bool = True
    use_worktrees: bool = True
    opencode_command: str = "opencode"
    routing_timeout: float = 15.0
    routing_confidence: float = 0.5
    show_task_updates: bool = False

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
                cli=row.get("cli"),
                bootstrap=row.get("bootstrap"),
                branches=tuple(str(b) for b in row.get("branches", [])),
                default_branch=row.get("default_branch"),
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
            clarification_timeout=max(0.01, float(voice_row.get("clarification_timeout", 60.0))),
            vad_threshold=min(1.0, max(0.0, float(voice_row.get("vad_threshold", 0.6)))),
            explicit_send=bool(voice_row.get("explicit_send", False)),
        )
        model_row = raw.get("models", {})
        models = ModelConfig(
            router=model_row.get("router"),
            manager=model_row.get("manager"),
            planner=model_row.get("planner"),
            worker=model_row.get("worker"),
            reviewer=model_row.get("reviewer"),
            integrator=model_row.get("integrator"),
            researcher=model_row.get("researcher"),
        )
        layout_row = raw.get("layout", {})
        layout = LayoutConfig(
            left_width=str(layout_row.get("left_width", "1fr")),
            right_width=str(layout_row.get("right_width", "1fr")),
            queue_height=str(layout_row.get("queue_height", "2fr")),
            stream_height=str(layout_row.get("stream_height", "3fr")),
        )
        backend_row = raw.get("backends", {})
        for key, val in backend_row.items():
            if val not in VALID_BACKENDS:
                raise ValueError(f"unknown backend {val!r} for role {key!r}")
        backends = BackendConfig(
            router=backend_row.get("router", "acp"),
            planner=backend_row.get("planner", "acp"),
            worker=backend_row.get("worker", "acp"),
            researcher=backend_row.get("researcher", "acp"),
        )
        eagle_row = raw.get("eagle", {})
        eagle = EagleConfig(
            enabled=bool(eagle_row.get("enabled", False)),
            port=int(eagle_row.get("port", EAGLE_DEFAULT_PORT)),
            allowed_extension_ids=tuple(
                str(eid) for eid in eagle_row.get("allowed_extension_ids", ())
            ),
            max_request_bytes=int(
                eagle_row.get("max_request_bytes", EAGLE_DEFAULT_MAX_REQUEST_BYTES)
            ),
            artifact_retention_days=int(
                eagle_row.get(
                    "artifact_retention_days", EAGLE_DEFAULT_ARTIFACT_RETENTION_DAYS
                )
            ),
        )
        data_dir = (base / str(settings.get("data_dir", "data"))).resolve()
        max_total_workers = max(1, int(settings.get("max_total_workers", 12)))
        if max_total_workers > 12:
            raise ValueError("max_total_workers must be between 1 and 12")
        return cls(
            root=base,
            data_dir=data_dir,
            projects=projects,
            voice=voice,
            models=models,
            layout=layout,
            backends=backends,
            eagle=eagle,
            batch_window=max(0.0, float(settings.get("batch_window", 0.25))),
            backlog_poll_interval=max(0.1, float(settings.get("backlog_poll_interval", 2.0))),
            idle_timeout=max(1.0, float(settings.get("idle_timeout", 900.0))),
            max_total_workers=max_total_workers,
            notification_history=max(10, int(settings.get("notification_history", 500))),
            auto_restart=bool(settings.get("auto_restart", True)),
            use_worktrees=bool(settings.get("use_worktrees", True)),
            opencode_command=str(settings.get("opencode_command", "opencode")),
            routing_timeout=max(1.0, float(settings.get("routing_timeout", 15.0))),
            routing_confidence=min(1.0, max(0.0, float(settings.get("routing_confidence", 0.5)))),
            show_task_updates=bool(settings.get("show_task_updates", False)),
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

    def add_project(self, project: ProjectConfig) -> MasterConfig:
        return replace(self, projects=self.projects + (project,))

    def update_project(self, name: str, **changes: Any) -> MasterConfig:
        projects = tuple(
            replace(p, **changes) if p.name == name else p
            for p in self.projects
        )
        return replace(self, projects=projects)

    def save(self, path: Path) -> None:
        lines: list[str] = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip() == "[[projects]]":
                    break
                lines.append(line)
        while lines and not lines[-1].strip():
            lines.pop()
        if lines:
            lines.append("")

        for p in self.projects:
            lines.append("[[projects]]")
            lines.append(f'name = "{p.name}"')
            lines.append(f'path = "{p.path}"')
            if p.aliases:
                aliases = ", ".join(f'"{a}"' for a in p.aliases)
                lines.append(f"aliases = [{aliases}]")
            if p.max_workers != 4:
                lines.append(f"max_workers = {p.max_workers}")
            if p.cli:
                lines.append(f'cli = "{p.cli}"')
            if p.bootstrap:
                lines.append(f'bootstrap = "{p.bootstrap}"')
            if p.branches:
                branches = ", ".join(f'"{b}"' for b in p.branches)
                lines.append(f"branches = [{branches}]")
            if p.default_branch:
                lines.append(f'default_branch = "{p.default_branch}"')
            lines.append("")

        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines), encoding="utf-8")
        tmp.replace(path)

    def validate_runtime(self) -> list[str]:
        errors: list[str] = []
        if shutil.which(self.opencode_command) is None:
            errors.append(f"OpenCode executable not found: {self.opencode_command}")
        if self.voice.enabled and shutil.which(self.voice.command[0]) is None:
            errors.append(f"voice executable not found: {self.voice.command[0]}")
        return errors
