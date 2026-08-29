from __future__ import annotations

import os
from pathlib import Path

from master.daemon import is_daemon_alive, read_pid_file, write_pid_file


def test_write_and_read_pid_file(tmp_path: Path):
    write_pid_file(tmp_path)
    pid = read_pid_file(tmp_path)
    assert pid == os.getpid()


def test_read_pid_file_missing(tmp_path: Path):
    assert read_pid_file(tmp_path) is None


def test_is_daemon_alive_with_running_process(tmp_path: Path):
    write_pid_file(tmp_path)
    assert is_daemon_alive(tmp_path) is True


def test_is_daemon_alive_with_dead_pid(tmp_path: Path):
    pid_path = tmp_path / "master.pid"
    pid_path.write_text("999999999")  # almost certainly not running
    assert is_daemon_alive(tmp_path) is False


def test_can_connect_to_socket(tmp_path: Path):
    from master.__main__ import _can_connect_to_daemon
    # No socket → False
    assert _can_connect_to_daemon(tmp_path) is False
