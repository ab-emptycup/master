from __future__ import annotations
import asyncio
import json
import time
import uuid
from pathlib import Path
from aiohttp import web
from tests.e2e.scenarios import ScriptedResponse, CapturedRequest


class FakeOpenCodeServer:
    def __init__(self, mode: str = "scripted", port: int = 0):
        self._mode = mode
        self._port = port
        self._app = web.Application()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._scripts: dict[str, list[ScriptedResponse]] = {}
        self._sessions: dict[str, dict] = {}
        self._requests: list[CapturedRequest] = []
        self._recording: Path | None = None
        self._recorded_pairs: list = []
        self._upstream: str | None = None
        self._upstream_sid_map: dict[str, str] = {}
        self._setup_routes()

    def _setup_routes(self) -> None:
        self._app.router.add_get("/global/health", self._health)
        self._app.router.add_post("/session", self._create_session)
        self._app.router.add_post("/session/{sid}/message", self._message)
        self._app.router.add_post("/session/{sid}/prompt_async", self._prompt_async)
        self._app.router.add_get("/session/{sid}/message", self._get_messages)
        self._app.router.add_post("/session/{sid}/abort", self._abort)
        self._app.router.add_delete("/session/{sid}", self._delete_session)
        self._app.router.add_get("/session/status", self._status)
        self._app.router.add_get("/event", self._events)

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", self._port)
        await self._site.start()

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    @property
    def url(self) -> str:
        assert self._site is not None
        sock = self._site._server.sockets[0]  # type: ignore[union-attr]
        return f"http://127.0.0.1:{sock.getsockname()[1]}"

    @property
    def requests(self) -> list[CapturedRequest]:
        return list(self._requests)

    @property
    def sessions(self) -> dict[str, dict]:
        return dict(self._sessions)

    def add_script(self, role: str, response: ScriptedResponse) -> None:
        self._scripts.setdefault(role, []).append(response)

    def add_scripts(self, role: str, responses: list[ScriptedResponse]) -> None:
        self._scripts.setdefault(role, []).extend(responses)

    def set_recording(self, path: Path) -> None:
        from tests.e2e.recorder import Recorder
        self._recording = path
        self._recorded_pairs = Recorder(path).load()

    def set_upstream(self, url: str) -> None:
        self._upstream = url

    def register_session(self, session_id: str, role: str) -> None:
        """Directly register a session with a known role (for harness use)."""
        self._sessions[session_id] = {"id": session_id, "title": f"{role} session", "role": role}

    def _capture(self, method: str, path: str, body: dict | None,
                 session_id: str | None = None) -> None:
        role = self._sessions.get(session_id, {}).get("role") if session_id else None
        self._requests.append(CapturedRequest(
            method=method, path=path, body=body,
            session_id=session_id, role=role, timestamp=time.monotonic(),
        ))

    def _find_response(self, role: str | None, prompt: str) -> dict:
        if self._mode == "replay" and self._recorded_pairs:
            from tests.e2e.recorder import Recorder
            prompt_hash = Recorder.hash_prompt(prompt)
            for pair in self._recorded_pairs:
                if pair.prompt_hash == prompt_hash and (role is None or pair.role == role):
                    return pair.response
        if role and role in self._scripts:
            for i, sr in enumerate(self._scripts[role]):
                if sr.matches(prompt):
                    self._scripts[role].pop(i)
                    resp = dict(sr.response)
                    if sr.structured is not None:
                        resp.setdefault("info", {})["structured"] = sr.structured
                    return resp
        return {"parts": [{"type": "text", "text": "ok"}]}

    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response({"healthy": True, "version": "fake-1.0"})

    async def _create_session(self, request: web.Request) -> web.Response:
        body = await request.json()
        sid = body.get("id") or f"fake-{uuid.uuid4().hex[:8]}"
        role = self._infer_role(body.get("title", ""))
        self._sessions[sid] = {"id": sid, "title": body.get("title", ""), "role": role}
        self._capture("POST", "/session", body)

        if self._mode == "record" and self._upstream:
            import aiohttp as aio
            async with aio.ClientSession() as cs:
                async with cs.post(
                    f"{self._upstream}/session", json=body,
                ) as resp:
                    upstream_data = await resp.json()
                    self._upstream_sid_map[sid] = upstream_data["id"]

        return web.json_response({"id": sid})

    async def _message(self, request: web.Request) -> web.Response:
        sid = request.match_info["sid"]
        body = await request.json()
        self._capture("POST", f"/session/{sid}/message", body, sid)
        prompt = ""
        for part in body.get("parts", []):
            if part.get("type") == "text":
                prompt += part.get("text", "")
        role = self._sessions.get(sid, {}).get("role")

        if self._mode == "record" and self._upstream:
            import aiohttp as aio
            upstream_sid = self._upstream_sid_map.get(sid, sid)
            async with aio.ClientSession() as cs:
                async with cs.post(
                    f"{self._upstream}/session/{upstream_sid}/message", json=body,
                ) as upstream_resp:
                    response = await upstream_resp.json()
            if self._recording:
                from tests.e2e.recorder import Recorder
                Recorder(self._recording).write(
                    role=role or "unknown",
                    prompt_hash=Recorder.hash_prompt(prompt),
                    request=body,
                    response=response,
                )
            return web.json_response(response)

        response = self._find_response(role, prompt)
        return web.json_response(response)

    async def _prompt_async(self, request: web.Request) -> web.Response:
        sid = request.match_info["sid"]
        body = await request.json()
        self._capture("POST", f"/session/{sid}/prompt_async", body, sid)
        return web.Response(status=202)

    async def _get_messages(self, request: web.Request) -> web.Response:
        sid = request.match_info["sid"]
        self._capture("GET", f"/session/{sid}/message", None, sid)
        return web.json_response([])

    async def _abort(self, request: web.Request) -> web.Response:
        sid = request.match_info["sid"]
        self._capture("POST", f"/session/{sid}/abort", None, sid)
        return web.Response(status=200)

    async def _delete_session(self, request: web.Request) -> web.Response:
        sid = request.match_info["sid"]
        self._capture("DELETE", f"/session/{sid}", None, sid)
        self._sessions.pop(sid, None)
        return web.Response(status=200)

    async def _status(self, request: web.Request) -> web.Response:
        self._capture("GET", "/session/status", None)
        statuses = {sid: {"type": "idle"} for sid in self._sessions}
        return web.json_response(statuses)

    async def _events(self, request: web.Request) -> web.StreamResponse:
        self._capture("GET", "/event", None)
        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
        )
        await resp.prepare(request)
        try:
            while True:
                await asyncio.sleep(1)
        except (asyncio.CancelledError, ConnectionResetError):
            pass
        return resp

    def _infer_role(self, title: str) -> str:
        title_lower = title.lower()
        if "planner" in title_lower or "plan" in title_lower:
            return "planner"
        if "worker" in title_lower:
            return "worker"
        if "master" in title_lower or "router" in title_lower:
            return "master"
        return "unknown"
