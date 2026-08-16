from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from uuid import uuid4

from master.core.models import (
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
    now_iso,
)
from master.harness.acp import OpenCodeClient, OpenCodeError

PermissionPolicy = str | dict[str, object]


def available_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def process_identity(pid: int) -> str | None:
    result = subprocess.run(
        ["ps", "-o", "lstart=,command=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    identity = result.stdout.strip()
    return identity or None


def process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def autonomous_environment(
    *,
    permission_policy: PermissionPolicy = "allow",
    config: dict[str, object] | None = None,
) -> dict[str, str]:
    environment = os.environ.copy()
    content: dict[str, object] = {}
    configured = environment.get("OPENCODE_CONFIG_CONTENT")
    if configured:
        with suppress(json.JSONDecodeError):
            parsed = json.loads(configured)
            if isinstance(parsed, dict):
                content.update(parsed)
    if config:
        content.update(config)
    content["permission"] = permission_policy
    environment["OPENCODE_CONFIG_CONTENT"] = json.dumps(content)
    return environment


@dataclass(slots=True)
class SessionHandle:
    record: SessionRecord
    client: OpenCodeClient
    system_prompt: str
    process: asyncio.subprocess.Process | None = None
    last_used: float = field(default_factory=monotonic)
    prompt_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class SessionRegistry:
    def __init__(
        self,
        command: str,
        state: RuntimeState,
        persist: Callable[[], None],
    ) -> None:
        self.command = command
        self.state = state
        self.persist = persist
        self.handles: dict[str, SessionHandle] = {}
        self._username = os.environ.get("OPENCODE_SERVER_USERNAME")
        self._password = os.environ.get("OPENCODE_SERVER_PASSWORD")
        self.preserve_sessions = False

    async def start(
        self,
        role: SessionRole,
        project: str,
        cwd: Path,
        system_prompt: str,
        task_id: str | None = None,
        branch: str | None = None,
        *,
        permission_policy: PermissionPolicy = "allow",
        process_config: dict[str, object] | None = None,
        system_prompt_version: int = 0,
        tool_policy_version: int = 0,
        artifact_id: str | None = None,
        base_ref: str | None = None,
        base_sha: str | None = None,
    ) -> SessionHandle:
        port = available_port()
        url = f"http://127.0.0.1:{port}"
        record = SessionRecord(
            id=uuid4().hex,
            role=role,
            project=project,
            url=url,
            port=port,
            status=SessionStatus.STARTING,
            task_id=task_id,
            cwd=str(cwd),
            branch=branch,
            artifact_id=artifact_id,
            base_ref=base_ref,
            base_sha=base_sha,
            system_prompt_version=system_prompt_version,
            tool_policy_version=tool_policy_version,
        )
        process = await asyncio.create_subprocess_exec(
            self.command,
            "serve",
            "--hostname",
            "127.0.0.1",
            "--port",
            str(port),
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=autonomous_environment(
                permission_policy=permission_policy,
                config=process_config,
            ),
        )
        record.pid = process.pid
        record.process_identity = await asyncio.to_thread(process_identity, process.pid)
        client = OpenCodeClient(url, self._username, self._password)
        handle = SessionHandle(record, client, system_prompt, process)
        self.handles[record.id] = handle
        self.state.sessions[record.id] = record
        self.persist()
        try:
            await self._wait_until_ready(handle)
            session = await client.create_session(
                f"master:{role.value}:{project}" + (f":{task_id}" if task_id else "")
            )
            record.session_id = str(session["id"])
            record.status = SessionStatus.IDLE
            self.persist()
            return handle
        except BaseException:
            await self.stop(record.id)
            record.status = SessionStatus.FAILED
            self.persist()
            raise

    async def restore(self, system_prompts: dict[tuple[str, SessionRole], str]) -> None:
        for record_id, record in list(self.state.sessions.items()):
            if record.status in {SessionStatus.STOPPED, SessionStatus.FAILED}:
                continue
            client = OpenCodeClient(record.url, self._username, self._password)
            prompt = system_prompts.get((record.project, record.role), "")
            handle = SessionHandle(record, client, prompt)
            try:
                await asyncio.wait_for(client.health(), 1.5)
                if not record.session_id:
                    raise OpenCodeError("saved session has no OpenCode session id")
                await asyncio.wait_for(client.messages(record.session_id, limit=1), 2)
                statuses = await asyncio.wait_for(client.session_status(), 2)
            except (TimeoutError, OpenCodeError):
                self.handles[record_id] = handle
                await self.stop(record_id)
                record.status = SessionStatus.FAILED
                continue
            self.handles[record_id] = handle
            status = statuses.get(record.session_id, {})
            status_type = status.get("type") if isinstance(status, dict) else None
            record.status = (
                SessionStatus.BUSY if status_type in {"busy", "retry"} else SessionStatus.IDLE
            )
        self.persist()

    async def send(
        self,
        handle: SessionHandle,
        text: str,
        *,
        model: str | None = None,
        json_schema: dict[str, object] | None = None,
        schema_retries: int = 2,
    ) -> dict[str, object]:
        async with handle.prompt_lock:
            session_id = handle.record.session_id
            if session_id is None:
                raise RuntimeError("session is not initialized")
            if handle.record.status is SessionStatus.BUSY:
                await self.wait_until_idle(handle)
            handle.record.status = SessionStatus.BUSY
            handle.last_used = monotonic()
            handle.record.last_activity_at = now_iso()
            self.persist()
            progress = asyncio.create_task(self._track_progress(handle))
            try:
                response = await handle.client.prompt(
                    session_id,
                    text,
                    system=handle.system_prompt,
                    model=model,
                    json_schema=json_schema,
                    schema_retries=schema_retries,
                )
            except asyncio.CancelledError:
                progress.cancel()
                await asyncio.gather(progress, return_exceptions=True)
                with suppress(TimeoutError, OpenCodeError):
                    await asyncio.wait_for(handle.client.abort(session_id), 5)
                handle.record.status = SessionStatus.IDLE
                handle.last_used = monotonic()
                self.persist()
                raise
            except OpenCodeError:
                progress.cancel()
                await asyncio.gather(progress, return_exceptions=True)
                await self.stop(handle.record.id)
                handle.record.status = SessionStatus.FAILED
                self.persist()
                raise
            else:
                progress.cancel()
                await asyncio.gather(progress, return_exceptions=True)
                self._update_progress(handle, [response])
                with suppress(OpenCodeError):
                    self._update_progress(handle, await handle.client.messages(session_id))
                handle.record.status = SessionStatus.IDLE
                handle.last_used = monotonic()
                self.persist()
                return response

    async def _track_progress(self, handle: SessionHandle) -> None:
        session_id = handle.record.session_id
        if session_id is None:
            return
        while True:
            with suppress(OpenCodeError):
                self._update_progress(handle, await handle.client.messages(session_id))
            await asyncio.sleep(0.5)

    def _update_progress(self, handle: SessionHandle, messages: list[dict[str, object]]) -> None:
        token_count = session_token_count(messages)
        cache_read_token_count = max(
            handle.record.cache_read_token_count, session_cache_read_token_count(messages)
        )
        tail = session_tail_text(messages)
        current_values = (
            handle.record.latest_input_tokens,
            handle.record.latest_output_tokens,
            handle.record.latest_cache_read_tokens,
            handle.record.latest_cache_write_tokens,
            handle.record.latest_context_tokens,
            handle.record.cache_read_token_count,
        )
        usage = latest_token_usage(messages)
        usage_values = (
            (
                usage["input"],
                usage["output"],
                usage["cache_read"],
                usage["cache_write"],
                usage["context"],
                cache_read_token_count,
            )
            if usage is not None
            else current_values
        )
        if (
            token_count <= handle.record.token_count
            and tail == handle.record.session_tail
            and usage_values == current_values
        ):
            return
        if token_count > handle.record.token_count:
            handle.record.token_count = token_count
            handle.record.last_activity_at = now_iso()
        handle.record.session_tail = tail
        (
            handle.record.latest_input_tokens,
            handle.record.latest_output_tokens,
            handle.record.latest_cache_read_tokens,
            handle.record.latest_cache_write_tokens,
            handle.record.latest_context_tokens,
            handle.record.cache_read_token_count,
        ) = usage_values
        handle.last_used = monotonic()
        self.persist()

    async def wait_until_idle(self, handle: SessionHandle, timeout: float = 900.0) -> None:
        session_id = handle.record.session_id
        if session_id is None:
            raise RuntimeError("session is not initialized")
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            statuses = await handle.client.session_status()
            status = statuses.get(session_id, {})
            status_type = status.get("type") if isinstance(status, dict) else None
            if status_type not in {"busy", "retry"}:
                handle.record.status = SessionStatus.IDLE
                self.persist()
                return
            await asyncio.sleep(0.25)
        raise TimeoutError(f"OpenCode session {session_id} remained busy")

    async def stop(self, record_id: str) -> None:
        record = self.state.sessions.get(record_id)
        if self.preserve_sessions and record is not None and record.role is not SessionRole.PLANNER:
            self.persist()
            return
        handle = self.handles.pop(record_id, None)
        if handle is not None and record is not None and record.session_id:
            with suppress(TimeoutError, OpenCodeError):
                messages = await asyncio.wait_for(
                    handle.client.messages(record.session_id, request_timeout=2), 3
                )
                self._update_progress(handle, messages)
            with suppress(TimeoutError, OpenCodeError):
                await asyncio.wait_for(handle.client.delete_session(record.session_id), 2)
        if handle is not None and handle.process is not None:
            if handle.process.returncode is None:
                handle.process.terminate()
                try:
                    await asyncio.wait_for(handle.process.wait(), 3)
                except TimeoutError:
                    handle.process.kill()
                    await handle.process.wait()
        elif record is not None and record.pid and record.process_identity:
            identity = await asyncio.to_thread(process_identity, record.pid)
            if identity == record.process_identity:
                with suppress(ProcessLookupError, PermissionError):
                    os.kill(record.pid, signal.SIGTERM)
                for _ in range(30):
                    if not process_exists(record.pid):
                        break
                    await asyncio.sleep(0.1)
                else:
                    with suppress(ProcessLookupError, PermissionError):
                        os.kill(record.pid, signal.SIGKILL)
        if record is not None:
            record.status = SessionStatus.STOPPED
            record.pid = None
            record.process_identity = None
        self.persist()

    async def stop_all(self) -> None:
        await asyncio.gather(
            *(self.stop(record_id) for record_id in list(self.handles)),
            return_exceptions=True,
        )

    async def reap_idle(self, idle_timeout: float, preserve: set[str] | None = None) -> None:
        preserve = preserve or set()
        now = monotonic()
        expired = [
            record_id
            for record_id, handle in self.handles.items()
            if handle.record.status is SessionStatus.IDLE
            and handle.record.id not in preserve
            and now - handle.last_used >= idle_timeout
        ]
        await asyncio.gather(*(self.stop(record_id) for record_id in expired))

    async def _wait_until_ready(self, handle: SessionHandle) -> None:
        deadline = monotonic() + 15
        while monotonic() < deadline:
            if handle.process is not None and handle.process.returncode is not None:
                raise OpenCodeError(
                    f"OpenCode server exited with status {handle.process.returncode}"
                )
            try:
                health = await asyncio.wait_for(handle.client.health(), 1)
                if health.get("healthy"):
                    return
            except (TimeoutError, OpenCodeError):
                await asyncio.sleep(0.1)
        raise OpenCodeError(f"OpenCode server did not become ready at {handle.record.url}")


def session_token_count(messages: list[dict[str, object]]) -> int:
    total = 0
    for message in messages:
        info = message.get("info", message)
        if not isinstance(info, dict) or info.get("role") not in {None, "assistant"}:
            continue
        tokens = info.get("tokens")
        if not isinstance(tokens, dict):
            continue
        for value in tokens.values():
            if isinstance(value, dict):
                total += sum(item for item in value.values() if isinstance(item, int))
            elif isinstance(value, int):
                total += value
    return total


def session_cache_read_token_count(messages: list[dict[str, object]]) -> int:
    total = 0
    for message in messages:
        info = message.get("info", message)
        if not isinstance(info, dict) or info.get("role") not in {None, "assistant"}:
            continue
        tokens = info.get("tokens")
        if not isinstance(tokens, dict):
            continue
        cache = tokens.get("cache")
        if isinstance(cache, dict):
            total += max(0, int(cache.get("read", 0) or 0))
    return total


def latest_token_usage(messages: list[dict[str, object]]) -> dict[str, int] | None:
    result = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "context": 0}
    for message in reversed(messages):
        info = message.get("info", message)
        if not isinstance(info, dict) or info.get("role") not in {None, "assistant"}:
            continue
        tokens = info.get("tokens")
        if not isinstance(tokens, dict):
            continue
        cache = tokens.get("cache")
        result["input"] = max(0, int(tokens.get("input", 0) or 0))
        result["output"] = max(0, int(tokens.get("output", 0) or 0))
        if isinstance(cache, dict):
            result["cache_read"] = max(0, int(cache.get("read", 0) or 0))
            result["cache_write"] = max(0, int(cache.get("write", 0) or 0))
        result["context"] = result["input"] + result["cache_read"]
        return result
    return None


def session_tail_text(messages: list[dict[str, object]], max_lines: int = 12) -> str:
    lines: list[str] = []
    for message in messages:
        info = message.get("info", message)
        role = info.get("role", "worker") if isinstance(info, dict) else "worker"
        parts = message.get("parts", [])
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict) or part.get("type") != "text" or not part.get("text"):
                continue
            lines.extend(f"{role}: {part['text']}".splitlines())
    return "\n".join(lines[-max_lines:])
