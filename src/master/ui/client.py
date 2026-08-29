from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from rich.text import Text

from master.protocol import (
    answer_to_dict,
    card_from_dict,
    decode_message,
    encode_message,
)

logger = logging.getLogger(__name__)


class TUIClient:
    def __init__(self, socket_path: Path) -> None:
        self._socket_path = socket_path
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._read_task: asyncio.Task | None = None
        self._tui = None  # set in run()
        self.client_id: str | None = None
        self._orphaned_tasks: int = 0

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.open_unix_connection(
            str(self._socket_path),
        )
        # Read hello
        line = await asyncio.wait_for(self._reader.readline(), timeout=5)
        hello = decode_message(line)
        if hello and hello.get("type") == "hello":
            self.client_id = hello.get("client_id")

    async def disconnect(self) -> None:
        if self._read_task:
            self._read_task.cancel()
            try:
                await self._read_task
            except asyncio.CancelledError:
                pass
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass

    async def run(self, projects: tuple[str, ...] = (), version: str = "") -> None:
        from master.ui.app import MasterTUI

        self._tui = MasterTUI(
            on_input=self._on_input,
            on_answer=self._on_answer,
            projects=projects,
            on_queue_project=self._on_queue_project,
            version=version,
        )

        # Start socket read loop
        self._read_task = asyncio.create_task(self._read_loop())

        try:
            await self._tui.run_async()
        finally:
            await self.disconnect()

    async def send_input(self, text: str) -> None:
        await self._send({"type": "input", "text": text})

    async def _send(self, msg: dict) -> None:
        if self._writer:
            try:
                self._writer.write(encode_message(msg))
                await self._writer.drain()
            except (ConnectionError, OSError):
                logger.error("lost connection to daemon")

    async def _on_input(self, text: str) -> None:
        stripped = text.strip()
        # Handle client-local commands
        if stripped.lower() in ("/quit", "/exit"):
            if self._tui:
                self._tui.exit()
            return
        await self._send({"type": "input", "text": text})

    async def _on_answer(self, card_id: str, answers: list) -> None:
        await self._send({
            "type": "answer",
            "card_id": card_id,
            "answers": [answer_to_dict(a) if hasattr(a, "question_index") else a for a in answers],
        })

    async def _on_queue_project(self, project: str | None) -> None:
        projects = [project] if project else None
        await self._send({"type": "subscribe", "projects": projects})

    async def _read_loop(self) -> None:
        try:
            while self._reader:
                line = await self._reader.readline()
                if not line:
                    # Server disconnected
                    logger.info("daemon disconnected")
                    if self._tui and self._tui.is_running:
                        self._tui.add_event(None, Text("⚠ backend disconnected", style="bold red"))
                    break
                msg = decode_message(line)
                if msg:
                    await self._handle_server_message(msg)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("read loop error")

    async def _handle_server_message(self, msg: dict) -> None:
        msg_type = msg.get("type", "")

        if msg_type == "event":
            text = msg.get("text", "")
            if self._tui and self._tui.is_running:
                self._tui.add_event(None, text)

        elif msg_type == "inbox":
            cards = [card_from_dict(c) for c in msg.get("cards", [])]
            if self._tui and self._tui.is_running:
                self._tui.set_inbox_cards(cards)

        elif msg_type == "queue":
            lines = msg.get("lines", [])
            if self._tui and self._tui.is_running:
                rendered = self._render_queue(lines)
                self._tui.update_task_queue(rendered)

        elif msg_type == "clear_stream":
            if self._tui and self._tui.is_running:
                self._tui.clear_stream()

        elif msg_type == "ready":
            self._orphaned_tasks = msg.get("orphaned_tasks", 0)
            if self._orphaned_tasks and self._tui and self._tui.is_running:
                self._tui.add_event(
                    None,
                    Text(
                        f"⚑ {self._orphaned_tasks} orphaned task(s) available — /adopt all",
                        style="yellow",
                    ),
                )

        elif msg_type == "disconnect":
            reason = msg.get("reason", "unknown")
            if self._tui and self._tui.is_running:
                self._tui.add_event(None, Text(f"⚠ {reason}", style="bold red"))
                self._tui.exit()

        elif msg_type == "pong":
            pass

    @staticmethod
    def _format_tokens(n: int) -> str:
        if n <= 0:
            return ""
        if n < 1000:
            return f" [{n}]"
        if n < 1_000_000:
            return f" [{n / 1000:.1f}K]"
        return f" [{n / 1_000_000:.1f}M]"

    def _render_queue(self, lines: list[dict]) -> Text:
        if not lines:
            return Text("  (no tasks)", style="dim")

        _KIND_ICONS = {
            "feature": "☐ ", "research": "🔍", "bug": "🐛", "chore": "🔧",
        }
        _STATUS_STYLES = {
            "queued": "dim", "planning": "cyan", "running": "green",
            "reviewing": "yellow", "waiting": "yellow", "integrating": "cyan",
            "done": "green", "failed": "red", "cancelled": "dim",
        }

        result = Text()
        for task in lines:
            status = task.get("status", "queued")
            kind = task.get("kind", "") or "feature"
            style = _STATUS_STYLES.get(status, "")
            summary = task.get("summary", "")[:60]
            workers = task.get("active_workers", 0)
            orphaned = task.get("orphaned", False)
            token_count = task.get("input_tokens", 0) + task.get("output_tokens", 0)
            tokens = self._format_tokens(token_count)

            if status in ("done", "failed", "cancelled"):
                icon = "✓ " if status == "done" else "✗ "
            else:
                icon = _KIND_ICONS.get(kind, "☐ ")

            line = f"  {icon} {summary}"
            if workers:
                line += f" [{workers}w]"
            if orphaned:
                line += " (orphaned)"
            line += tokens

            task_text = Text(line + "\n", style=style, no_wrap=True)
            if tokens:
                task_text.stylize("grey50", len(line) - len(tokens))
            result.append_text(task_text)
        return result
