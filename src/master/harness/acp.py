from __future__ import annotations

import asyncio
import base64
import json
import threading
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from typing import Any


class OpenCodeError(RuntimeError):
    pass


class OpenCodeCapabilityError(OpenCodeError):
    pass


class OpenCodeStructuredOutputError(OpenCodeError):
    pass


class OpenCodeClient:
    """Async facade over the attachable OpenCode server API.

    OpenCode's ACP transport is stdio-only. The server API provides the same
    session operations while retaining the attach URL required by Master.
    """

    def __init__(
        self,
        base_url: str,
        username: str | None = None,
        password: str | None = None,
        timeout: float = 900.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._authorization: str | None = None
        if password is not None:
            credentials = f"{username or 'opencode'}:{password}".encode()
            self._authorization = "Basic " + base64.b64encode(credentials).decode()

    async def health(self) -> dict[str, Any]:
        result = await self._request("GET", "/global/health")
        if not isinstance(result, dict):
            raise OpenCodeError("OpenCode returned an invalid health response")
        return result

    async def create_session(self, title: str, parent_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"title": title}
        if parent_id is not None:
            body["parentID"] = parent_id
        result = await self._request("POST", "/session", body)
        if not isinstance(result, dict) or "id" not in result:
            raise OpenCodeError("OpenCode did not return a session id")
        return result

    async def prompt(
        self,
        session_id: str,
        text: str,
        *,
        system: str | None = None,
        agent: str | None = None,
        model: str | None = None,
        json_schema: dict[str, Any] | None = None,
        schema_retries: int = 2,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"parts": [{"type": "text", "text": text}]}
        if system:
            body["system"] = system
        if agent:
            body["agent"] = agent
        if model:
            provider, _, model_id = model.partition("/")
            if model_id:
                body["model"] = {"providerID": provider, "modelID": model_id}
            else:
                body["model"] = {"modelID": model}
        if json_schema is not None:
            body["format"] = {
                "type": "json_schema",
                "schema": json_schema,
                "retryCount": schema_retries,
            }
        try:
            result = await self._request("POST", f"/session/{session_id}/message", body)
        except OpenCodeError as exc:
            if json_schema is not None and any(
                token in str(exc).casefold() for token in ("format", "json_schema", "retrycount")
            ):
                raise OpenCodeCapabilityError(
                    "OpenCode does not support the required JSON-schema prompt contract"
                ) from exc
            raise
        if not isinstance(result, dict):
            raise OpenCodeError("OpenCode returned an invalid prompt response")
        return result

    async def prompt_async(
        self,
        session_id: str,
        text: str,
        *,
        system: str | None = None,
        agent: str | None = None,
    ) -> None:
        body: dict[str, Any] = {"parts": [{"type": "text", "text": text}]}
        if system:
            body["system"] = system
        if agent:
            body["agent"] = agent
        await self._request("POST", f"/session/{session_id}/prompt_async", body)

    async def messages(
        self,
        session_id: str,
        limit: int | None = None,
        request_timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        suffix = f"?limit={limit}" if limit is not None else ""
        result = await self._request(
            "GET", f"/session/{session_id}/message{suffix}", timeout=request_timeout
        )
        return result if isinstance(result, list) else []

    async def abort(self, session_id: str) -> None:
        await self._request("POST", f"/session/{session_id}/abort")

    async def delete_session(self, session_id: str) -> None:
        await self._request("DELETE", f"/session/{session_id}")

    async def session_status(self) -> dict[str, Any]:
        result = await self._request("GET", "/session/status")
        return result if isinstance(result, dict) else {}

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any] | BaseException | None] = asyncio.Queue()
        loop = asyncio.get_running_loop()
        stop = threading.Event()

        def consume() -> None:
            request = self._build_request("GET", "/event", None)
            try:
                with urllib.request.urlopen(request, timeout=None) as response:
                    event_data: list[str] = []
                    for raw_line in response:
                        if stop.is_set():
                            break
                        line = raw_line.decode(errors="replace").rstrip("\r\n")
                        if line.startswith("data:"):
                            event_data.append(line[5:].lstrip())
                        elif not line and event_data:
                            try:
                                event = json.loads("\n".join(event_data))
                                loop.call_soon_threadsafe(queue.put_nowait, event)
                            except json.JSONDecodeError:
                                pass
                            event_data.clear()
            except BaseException as exc:
                if not stop.is_set():
                    loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        thread = threading.Thread(target=consume, daemon=True, name="opencode-events")
        thread.start()
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, BaseException):
                    raise OpenCodeError(f"OpenCode event stream failed: {item}") from item
                yield item
        finally:
            stop.set()

    async def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        request = self._build_request(method, path, body)

        def perform() -> Any:
            try:
                with urllib.request.urlopen(
                    request, timeout=self.timeout if timeout is None else timeout
                ) as response:
                    raw = response.read()
                    if not raw:
                        return None
                    return json.loads(raw)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode(errors="replace")
                raise OpenCodeError(
                    f"OpenCode {method} {path} failed ({exc.code}): {detail}"
                ) from exc
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                raise OpenCodeError(f"OpenCode {method} {path} failed: {exc}") from exc

        return await asyncio.to_thread(perform)

    def _build_request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
    ) -> urllib.request.Request:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self._authorization:
            headers["Authorization"] = self._authorization
        return urllib.request.Request(
            self.base_url + path,
            data=data,
            headers=headers,
            method=method,
        )


def response_text(response: dict[str, Any]) -> str:
    return "\n".join(
        str(part.get("text", ""))
        for part in response.get("parts", [])
        if isinstance(part, dict) and part.get("type") == "text"
    ).strip()


def structured_response(response: dict[str, Any]) -> dict[str, Any]:
    info = response.get("info")
    if not isinstance(info, dict):
        raise OpenCodeCapabilityError(
            "OpenCode response does not expose structured-output metadata"
        )
    error = info.get("error")
    if error:
        name = error.get("name") if isinstance(error, dict) else type(error).__name__
        data = error.get("data") if isinstance(error, dict) else None
        message = error.get("message") if isinstance(error, dict) else str(error)
        if not message and isinstance(data, dict):
            message = data.get("message")
        if name == "StructuredOutputError":
            raise OpenCodeStructuredOutputError(
                f"OpenCode structured output failed: {message or name}"
            )
        raise OpenCodeError(f"OpenCode prompt failed: {message or name}")
    value = info.get("structured")
    if value is None:
        value = info.get("structured_output")
    if not isinstance(value, dict):
        raise OpenCodeCapabilityError(
            "OpenCode response omitted info.structured for a JSON-schema prompt"
        )
    return value
