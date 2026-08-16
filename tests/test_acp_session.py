from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from master.core.models import RuntimeState, SessionRecord, SessionRole, SessionStatus
from master.harness.acp import (
    OpenCodeCapabilityError,
    OpenCodeClient,
    OpenCodeError,
    OpenCodeStructuredOutputError,
    response_text,
    structured_response,
)
from master.harness.session import (
    SessionHandle,
    SessionRegistry,
    autonomous_environment,
    session_token_count,
)


class Handler(BaseHTTPRequestHandler):
    requests: list[tuple[str, str, dict[str, Any] | None, str | None]] = []

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/global/health":
            self._send(200, {"healthy": True, "version": "test"})
        elif self.path == "/session/status":
            self._send(200, {"ses-1": {"type": "idle"}})
        else:
            self._send(404, {"error": "missing"})

    def do_POST(self) -> None:  # noqa: N802
        body = self._body()
        self.requests.append(("POST", self.path, body, self.headers.get("Authorization")))
        if self.path == "/session":
            self._send(200, {"id": "ses-1", "title": body["title"]})
        elif self.path == "/session/ses-1/message":
            if "format" in body:
                self._send(200, {"info": {"structured": {"answer": "ok"}}, "parts": []})
            else:
                self._send(200, {"parts": [{"type": "text", "text": "agent result"}]})
        elif self.path.endswith("/abort"):
            self._send(200, True)
        else:
            self._send(500, {"error": "bad request"})

    def do_DELETE(self) -> None:  # noqa: N802
        self.requests.append(("DELETE", self.path, None, self.headers.get("Authorization")))
        self._send(200, True)

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length) or b"{}")

    def _send(self, status: int, body: Any) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def server() -> tuple[str, type[Handler]]:
    Handler.requests = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", Handler
    finally:
        httpd.shutdown()
        thread.join()


@pytest.mark.asyncio
async def test_opencode_client_session_flow(server: tuple[str, type[Handler]]) -> None:
    url, handler = server
    client = OpenCodeClient(url, "user", "password")

    assert (await client.health())["healthy"]
    session = await client.create_session("worker")
    result = await client.prompt(session["id"], "do work", system="be concise")
    await client.delete_session(session["id"])

    assert response_text(result) == "agent result"
    prompt = next(row for row in handler.requests if row[1].endswith("/message"))
    assert prompt[2]["parts"][0]["text"] == "do work"
    assert prompt[2]["system"] == "be concise"
    assert prompt[3].startswith("Basic ")


@pytest.mark.asyncio
async def test_opencode_client_surfaces_http_error(server: tuple[str, type[Handler]]) -> None:
    client = OpenCodeClient(server[0])

    with pytest.raises(OpenCodeError, match="500"):
        await client.prompt_async("missing", "hello")


def test_response_text_ignores_non_text_parts() -> None:
    response = {
        "parts": [
            {"type": "reasoning", "text": "hidden"},
            {"type": "text", "text": "one"},
            {"type": "text", "text": "two"},
        ]
    }

    assert response_text(response) == "one\ntwo"


@pytest.mark.asyncio
async def test_structured_prompt_sends_schema_and_extracts_result(
    server: tuple[str, type[Handler]],
) -> None:
    client = OpenCodeClient(server[0])
    result = await client.prompt("ses-1", "route", json_schema={"type": "object"})

    assert structured_response(result) == {"answer": "ok"}
    request = next(row for row in server[1].requests if row[1].endswith("/message"))
    assert request[2]["format"] == {
        "type": "json_schema",
        "schema": {"type": "object"},
        "retryCount": 2,
    }


def test_structured_response_surfaces_capability_and_model_errors() -> None:
    with pytest.raises(OpenCodeCapabilityError, match="omitted info.structured"):
        structured_response({"info": {}, "parts": []})
    with pytest.raises(OpenCodeStructuredOutputError, match="invalid JSON"):
        structured_response(
            {
                "info": {
                    "error": {"name": "StructuredOutputError", "message": "invalid JSON"}
                }
            }
        )


def test_session_token_count_sums_assistant_usage() -> None:
    messages = [
        {"info": {"role": "user"}},
        {
            "info": {
                "role": "assistant",
                "tokens": {
                    "input": 120,
                    "output": 30,
                    "reasoning": 10,
                    "cache": {"read": 40, "write": 5},
                },
            }
        },
    ]

    assert session_token_count(messages) == 205


def test_registry_progress_updates_worker_tokens_and_activity() -> None:
    record = SessionRecord(
        "worker",
        SessionRole.WORKER,
        "alpha",
        "http://example.test",
        1234,
        SessionStatus.BUSY,
        session_id="session",
        token_count=10,
        last_activity_at="2026-08-13T12:00:00+00:00",
    )
    persisted: list[int] = []
    registry = SessionRegistry(
        "opencode", RuntimeState(sessions={record.id: record}), lambda: persisted.append(1)
    )
    handle = SessionHandle(record, FakeClient(), "system")  # type: ignore[arg-type]

    registry._update_progress(
        handle,
        [
            {
                "info": {"role": "assistant", "tokens": {"input": 20, "output": 5}},
                "parts": [{"type": "text", "text": "progress"}],
            }
        ],
    )

    assert record.token_count == 25
    assert record.latest_input_tokens == 20
    assert record.latest_output_tokens == 5
    assert record.latest_context_tokens == 20
    assert record.session_tail == "assistant: progress"
    assert record.last_activity_at != "2026-08-13T12:00:00+00:00"
    assert persisted == [1]


def test_registry_progress_accumulates_cache_reads_across_assistant_messages() -> None:
    record = SessionRecord(
        "worker",
        SessionRole.WORKER,
        "alpha",
        "http://example.test",
        1234,
        SessionStatus.BUSY,
    )
    registry = SessionRegistry("opencode", RuntimeState(sessions={record.id: record}), lambda: None)
    handle = SessionHandle(record, FakeClient(), "system")  # type: ignore[arg-type]

    registry._update_progress(
        handle,
        [
            {
                "info": {
                    "role": "assistant",
                    "tokens": {"input": 100, "output": 20, "cache": {"read": 900}},
                }
            },
            {
                "info": {
                    "role": "assistant",
                    "tokens": {"input": 200, "output": 30, "cache": {"read": 100}},
                }
            },
        ],
    )

    assert record.token_count == 1_350
    assert record.latest_cache_read_tokens == 100
    assert record.cache_read_token_count == 1_000


def test_autonomous_environment_allows_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"share":"disabled"}')

    content = json.loads(autonomous_environment()["OPENCODE_CONFIG_CONTENT"])

    assert content == {"share": "disabled", "permission": "allow"}


def test_autonomous_environment_can_deny_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)

    content = json.loads(
        autonomous_environment(permission_policy={"*": "deny"})[
            "OPENCODE_CONFIG_CONTENT"
        ]
    )

    assert content == {"permission": {"*": "deny"}}


class FakeProcess:
    pid = 123
    returncode: int | None = None

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class FakeClient:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.deleted = False

    async def health(self) -> dict[str, Any]:
        return {"healthy": True}

    async def create_session(self, title: str) -> dict[str, str]:
        return {"id": "oc-1"}

    async def prompt(self, session_id: str, text: str, **kwargs: object) -> dict[str, Any]:
        return {"parts": [{"type": "text", "text": text}]}

    async def messages(self, session_id: str, **_: object) -> list[dict[str, Any]]:
        return []

    async def delete_session(self, session_id: str) -> None:
        self.deleted = True


class ErrorClient(FakeClient):
    async def prompt(self, session_id: str, text: str, **kwargs: object) -> dict[str, Any]:
        raise OpenCodeError("prompt failed")


class UsageClient(FakeClient):
    async def messages(self, session_id: str, **_: object) -> list[dict[str, Any]]:
        return [{"info": {"role": "assistant", "tokens": {"input": 20, "output": 5}}}]


@pytest.mark.asyncio
async def test_send_records_final_token_usage() -> None:
    record = SessionRecord(
        "record",
        SessionRole.WORKER,
        "alpha",
        "http://example.test",
        1234,
        SessionStatus.IDLE,
        session_id="session",
    )
    registry = SessionRegistry("opencode", RuntimeState(sessions={record.id: record}), lambda: None)
    handle = SessionHandle(record, UsageClient(), "system")  # type: ignore[arg-type]

    await registry.send(handle, "hello")

    assert record.token_count == 25
    assert record.latest_input_tokens == 20
    assert record.latest_output_tokens == 5


@pytest.mark.asyncio
async def test_session_registry_lifecycle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    process = FakeProcess()

    async def create_process(*args: object, **kwargs: object) -> FakeProcess:
        return process

    monkeypatch.setattr("master.harness.session.asyncio.create_subprocess_exec", create_process)
    monkeypatch.setattr("master.harness.session.OpenCodeClient", FakeClient)
    state = RuntimeState()
    persisted: list[int] = []
    registry = SessionRegistry("opencode", state, lambda: persisted.append(1))

    handle = await registry.start(SessionRole.WORKER, "alpha", tmp_path, "system", "task")
    result = await registry.send(handle, "hello")

    assert response_text(result) == "hello"
    assert handle.record.status is SessionStatus.IDLE
    assert handle.record.cwd == str(tmp_path)
    await registry.stop(handle.record.id)
    assert handle.record.status is SessionStatus.STOPPED
    assert persisted


@pytest.mark.asyncio
async def test_prompt_failure_terminates_owned_process() -> None:
    process = FakeProcess()
    record = SessionRecord(
        "record",
        SessionRole.WORKER,
        "alpha",
        "http://example.test",
        1234,
        SessionStatus.IDLE,
        session_id="session",
    )
    state = RuntimeState(sessions={record.id: record})
    registry = SessionRegistry("opencode", state, lambda: None)
    handle = SessionHandle(record, ErrorClient(), "system", process)  # type: ignore[arg-type]
    registry.handles[record.id] = handle

    with pytest.raises(OpenCodeError, match="prompt failed"):
        await registry.send(handle, "hello")

    assert process.returncode == 0
    assert record.status is SessionStatus.FAILED
    assert record.id not in registry.handles


@pytest.mark.asyncio
async def test_idle_reaper_preserves_active_handles() -> None:
    record = SessionRecord(
        "record",
        SessionRole.MANAGER,
        "alpha",
        "http://example.test",
        1234,
        SessionStatus.IDLE,
        session_id="session",
    )
    state = RuntimeState(sessions={record.id: record})
    registry = SessionRegistry("opencode", state, lambda: None)
    handle = SessionHandle(record, FakeClient(), "system", last_used=0)  # type: ignore[arg-type]
    registry.handles[record.id] = handle

    await registry.reap_idle(0, {record.id})
    assert record.id in registry.handles

    await registry.reap_idle(0)
    assert record.status is SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_restored_pid_identity_mismatch_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = SessionRecord(
        "record",
        SessionRole.MANAGER,
        "alpha",
        "http://example.test",
        1234,
        SessionStatus.IDLE,
        session_id="session",
        pid=999,
        process_identity="original",
    )
    state = RuntimeState(sessions={record.id: record})
    registry = SessionRegistry("opencode", state, lambda: None)
    registry.handles[record.id] = SessionHandle(  # type: ignore[arg-type]
        record, FakeClient(), "system"
    )
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr("master.harness.session.process_identity", lambda pid: "different")
    monkeypatch.setattr(
        "master.harness.session.os.kill", lambda pid, sig: signals.append((pid, sig))
    )

    await registry.stop(record.id)

    assert signals == []
    assert record.status is SessionStatus.STOPPED
