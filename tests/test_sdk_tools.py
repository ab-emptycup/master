"""Tests for SDK agent tool implementations."""
from __future__ import annotations

from pathlib import Path

import pytest

from master.sessions._tool_impl import list_files, read_file, run_command, write_file


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hello')\n")
    (tmp_path / "README.md").write_text("# Project\n")
    return tmp_path


def test_read_file(project: Path) -> None:
    result = read_file(project, "src/main.py")
    assert "print('hello')" in result


def test_read_file_missing(project: Path) -> None:
    result = read_file(project, "missing.py")
    assert "not found" in result


def test_read_file_rejects_path_escape(project: Path) -> None:
    with pytest.raises(ValueError, match="escapes project root"):
        read_file(project, "../../etc/passwd")


def test_write_file(project: Path) -> None:
    result = write_file(project, "new.txt", "content")
    assert "wrote" in result
    assert (project / "new.txt").read_text() == "content"


def test_write_file_creates_directories(project: Path) -> None:
    write_file(project, "deep/nested/file.py", "code")
    assert (project / "deep" / "nested" / "file.py").read_text() == "code"


def test_write_file_rejects_path_escape(project: Path) -> None:
    with pytest.raises(ValueError, match="escapes project root"):
        write_file(project, "../outside.txt", "bad")


def test_run_command(project: Path) -> None:
    result = run_command(project, "echo hello")
    assert "exit 0" in result
    assert "hello" in result


def test_run_command_captures_stderr(project: Path) -> None:
    result = run_command(project, "echo err >&2")
    assert "err" in result


def test_run_command_reports_nonzero_exit(project: Path) -> None:
    result = run_command(project, "exit 1")
    assert "exit 1" in result


def test_list_files(project: Path) -> None:
    result = list_files(project, ".")
    assert "src/" in result
    assert "README.md" in result


def test_list_files_subdirectory(project: Path) -> None:
    result = list_files(project, "src")
    assert "main.py" in result


def test_list_files_missing_directory(project: Path) -> None:
    result = list_files(project, "nonexistent")
    assert "not found" in result


def test_list_files_rejects_path_escape(project: Path) -> None:
    with pytest.raises(ValueError, match="escapes project root"):
        list_files(project, "../../")
