from __future__ import annotations

import os
import pty
import select
import signal
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

from master.__main__ import preserve_terminal_input

CHILD_SCRIPT = """
import asyncio
import os
import sys
import tempfile
import tty
from pathlib import Path

import master.__main__ as cli

mode = sys.argv[1]

class Config:
    voice = type("Voice", (), {"enabled": False})()
    auto_restart = False
    data_dir = Path(tempfile.mkdtemp())

class Application:
    def __init__(self, config):
        pass

    async def run(self):
        tty.setraw(sys.stdin.fileno())
        os.write(sys.stdout.fileno(), b"RAW\\n")
        if mode == "error":
            raise RuntimeError("original failure")
        if mode == "signal":
            await asyncio.Event().wait()

cli.MasterConfig.load = lambda path: Config()
cli.MasterApp = Application
raise SystemExit(cli.main(["run"]))
"""


def _run_master(slave_fd: int, mode: str) -> subprocess.Popen[bytes]:
    root = Path(__file__).parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    return subprocess.Popen(
        [sys.executable, "-c", CHILD_SCRIPT, mode],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
        cwd=root,
        env=env,
    )


def _read_until(master_fd: int, marker: bytes, timeout: float = 5.0) -> bytes:
    output = b""
    deadline = time.monotonic() + timeout
    while marker not in output and time.monotonic() < deadline:
        readable, _, _ = select.select([master_fd], [], [], 0.1)
        if readable:
            output += os.read(master_fd, 4096)
    assert marker in output, output
    return output


def _terminal_settings(fd: int) -> list[object]:
    settings = termios.tcgetattr(fd)
    settings[3] &= ~termios.PENDIN
    return settings


def test_restore_failure_does_not_mask_application_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class TerminalInput:
        @staticmethod
        def isatty() -> bool:
            return True

        @staticmethod
        def fileno() -> int:
            return 0

    monkeypatch.setattr(sys, "stdin", TerminalInput())
    monkeypatch.setattr(termios, "tcgetattr", lambda fd: [0, 0, 0, 0, 0, 0, []])

    def fail_restore(fd: int, when: int, settings: list[object]) -> None:
        raise termios.error(5, "restore failed")

    monkeypatch.setattr(termios, "tcsetattr", fail_restore)

    with pytest.raises(RuntimeError, match="original failure"), preserve_terminal_input():
        raise RuntimeError("original failure")


@pytest.mark.parametrize(("mode", "returncode"), [("normal", 0), ("error", 1)])
def test_master_restores_terminal_after_exit(mode: str, returncode: int) -> None:
    master_fd, slave_fd = pty.openpty()
    original = _terminal_settings(slave_fd)
    try:
        process = _run_master(slave_fd, mode)
        _read_until(master_fd, b"RAW\n")

        assert process.wait(timeout=5) == returncode
        assert _terminal_settings(slave_fd) == original
    finally:
        os.close(master_fd)
        os.close(slave_fd)


def test_master_restores_terminal_before_termination_signal() -> None:
    master_fd, slave_fd = pty.openpty()
    original = _terminal_settings(slave_fd)
    try:
        process = _run_master(slave_fd, "signal")
        _read_until(master_fd, b"RAW\n")

        process.send_signal(signal.SIGTERM)

        assert process.wait(timeout=5) == -signal.SIGTERM
        assert _terminal_settings(slave_fd) == original
    finally:
        os.close(master_fd)
        os.close(slave_fd)


def test_enter_backspace_and_keys_work_after_master_exit() -> None:
    master_fd, slave_fd = pty.openpty()
    original = termios.tcgetattr(slave_fd)
    try:
        process = _run_master(slave_fd, "normal")
        _read_until(master_fd, b"RAW\n")
        assert process.wait(timeout=5) == 0

        reader = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "value = input(); print('RESULT:' + value, flush=True)",
            ],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
        erase = bytes(original[6][termios.VERASE])
        os.write(master_fd, b"abc" + erase + b"D\n")

        output = _read_until(master_fd, b"RESULT:abD")
        assert reader.wait(timeout=5) == 0
        assert b"RESULT:abD" in output
    finally:
        os.close(master_fd)
        os.close(slave_fd)
