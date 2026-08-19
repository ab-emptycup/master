"""Local function-tool adapters for SDK-backed agents.

Provides file access, search, and command execution tools that run
within the assigned project worktree. All tools enforce cwd boundaries
and use the existing approval policy.
"""
from __future__ import annotations

from pathlib import Path


def make_tools(cwd: Path) -> list:
    """Build the function-tool list for an SDK agent working in cwd."""
    from master.sessions._tool_impl import (
        list_files,
        read_file,
        run_command,
        write_file,
    )

    def _read(path: str) -> str:
        return read_file(cwd, path)

    def _write(path: str, content: str) -> str:
        return write_file(cwd, path, content)

    def _run(command: str) -> str:
        return run_command(cwd, command)

    def _list(directory: str = ".") -> str:
        return list_files(cwd, directory)

    try:
        from agents import function_tool
        return [
            function_tool(
                _read, name_override="read_file",
                description_override="Read a file. Path relative to project root.",
            ),
            function_tool(
                _write, name_override="write_file",
                description_override="Write to a file. Path relative to project root.",
            ),
            function_tool(
                _run, name_override="run_command",
                description_override="Run a shell command in the project directory.",
            ),
            function_tool(
                _list, name_override="list_files",
                description_override="List files in a directory relative to project root.",
            ),
        ]
    except ImportError:
        return []
