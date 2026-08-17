"""Tests for OpenCodeClient port parsing."""
from __future__ import annotations

import asyncio

import pytest

from master.sessions.client import OpenCodeClient


class FakeStdout:
    """Simulate subprocess stdout with pre-set lines."""

    def __init__(self, lines: list[bytes]) -> None:
        self._lines = iter(lines)

    async def readline(self) -> bytes:
        try:
            return next(self._lines)
        except StopIteration:
            # EOF — block forever like a real process would
            await asyncio.Event().wait()
            return b""


class FakeProc:
    def __init__(self, lines: list[bytes]) -> None:
        self.stdout = FakeStdout(lines)
        self.pid = 12345


async def test_read_port_from_real_opencode_output():
    """Should parse port from actual opencode serve output format."""
    client = OpenCodeClient()
    proc = FakeProc([
        b"Warning: OPENCODE_SERVER_PASSWORD is not set; server is unsecured.\n",
        b"opencode server listening on http://127.0.0.1:52665\n",
    ])
    port = await asyncio.wait_for(client._read_port(proc), timeout=2.0)
    assert port == 52665


async def test_read_port_with_explicit_port_keyword():
    """Should also parse lines that say 'port' explicitly."""
    client = OpenCodeClient()
    proc = FakeProc([
        b"server started on port 8080\n",
    ])
    port = await asyncio.wait_for(client._read_port(proc), timeout=2.0)
    assert port == 8080


async def test_read_port_skips_non_port_lines():
    """Should skip warning lines that don't contain port info."""
    client = OpenCodeClient()
    proc = FakeProc([
        b"some warning\n",
        b"another warning\n",
        b"listening on http://127.0.0.1:3000\n",
    ])
    port = await asyncio.wait_for(client._read_port(proc), timeout=2.0)
    assert port == 3000
