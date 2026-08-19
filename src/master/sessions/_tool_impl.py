"""Tool implementations for SDK agents. Pure functions, no SDK dependency."""
from __future__ import annotations

import subprocess
from pathlib import Path

MAX_OUTPUT = 50_000


def _resolve_safe(cwd: Path, relative: str) -> Path:
    """Resolve a relative path, ensuring it stays within cwd."""
    target = (cwd / relative).resolve()
    if not str(target).startswith(str(cwd.resolve())):
        raise ValueError(f"path escapes project root: {relative}")
    return target


def read_file(cwd: Path, path: str) -> str:
    target = _resolve_safe(cwd, path)
    if not target.is_file():
        return f"error: {path} not found"
    content = target.read_text(encoding="utf-8", errors="replace")
    if len(content) > MAX_OUTPUT:
        return content[:MAX_OUTPUT] + f"\n... truncated ({len(content)} chars total)"
    return content


def write_file(cwd: Path, path: str, content: str) -> str:
    target = _resolve_safe(cwd, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"wrote {len(content)} chars to {path}"


def run_command(cwd: Path, command: str) -> str:
    try:
        result = subprocess.run(
            command, shell=True, cwd=cwd,
            capture_output=True, text=True, timeout=120,
        )
        output = result.stdout + result.stderr
        if len(output) > MAX_OUTPUT:
            output = output[:MAX_OUTPUT] + "\n... truncated"
        return f"exit {result.returncode}\n{output}"
    except subprocess.TimeoutExpired:
        return "error: command timed out after 120s"


def list_files(cwd: Path, directory: str = ".") -> str:
    target = _resolve_safe(cwd, directory)
    if not target.is_dir():
        return f"error: {directory} not found or not a directory"
    entries = sorted(target.iterdir())
    lines = []
    for entry in entries[:200]:
        rel = entry.relative_to(cwd)
        suffix = "/" if entry.is_dir() else ""
        lines.append(f"{rel}{suffix}")
    if len(entries) > 200:
        lines.append(f"... {len(entries) - 200} more entries")
    return "\n".join(lines)
