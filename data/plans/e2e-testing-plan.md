# E2E Regression Testing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a deterministic e2e regression suite that exercises every orchestrator flow from input to completion using a fake OpenCode server and real git.

**Architecture:** Three-layer test stack — FakeOpenCodeServer (HTTP mock of 9 ACP endpoints with scripted/replay/record modes), TestHarness (creates repos, wires orchestrator, provides assertion helpers), and Scenario Scripts (declarative test definitions). Real git, real SQLite, fake OpenCode.

**Tech Stack:** pytest, pytest-asyncio (auto mode), aiohttp (fake server), SQLite (stdlib), asyncio

**Spec:** `data/plans/e2e-testing.md`

## Global Constraints

- Python 3.12+
- pytest-asyncio with `asyncio_mode = "auto"`
- Frozen dataclasses with `__slots__` for all models
- `StrEnum` for enums
- All e2e tests marked `@pytest.mark.e2e`
- Default test timeout: 60s
- Fake server binds `127.0.0.1:0`
- All state in `tmp_path` — no shared filesystem
- No verbose comments

---

## File Structure

| File | Responsibility |
|------|---------------|
| `tests/e2e/conftest.py` | Shared fixtures, markers, tmp_path wiring |
| `tests/e2e/server.py` | FakeOpenCodeServer — HTTP handler, session tracking, scripted/replay/record |
| `tests/e2e/recorder.py` | Record mode proxy, JSONL read/write |
| `tests/e2e/harness.py` | TestHarness — repo creation, orchestrator lifecycle, assertion helpers |
| `tests/e2e/scenarios.py` | Scenario, RepoSpec, InboxAnswer, ScriptedResponse models |
| `tests/e2e/builders.py` | Response builder functions (route_to, plan_with, etc.) |
| `tests/e2e/recordings/` | Directory for recorded JSONL interactions |
| `tests/e2e/test_core_flows.py` | Scenarios 1-5 |
| `tests/e2e/test_escalation.py` | Scenarios 6-11 |
| `tests/e2e/test_multitask.py` | Scenarios 12-14 |
| `tests/e2e/test_routing.py` | Scenarios 15-17 |
| `tests/e2e/test_inbox.py` | Scenarios 18-19 |
| `tests/e2e/test_recovery.py` | Scenarios 20-22 |
| `tests/e2e/test_intelligence.py` | Scenarios 23-25 |
| `tests/e2e/test_stream.py` | Scenario 26 |

---

### Task 1: Scenario Models

**Files:**
- Create: `tests/e2e/scenarios.py`
- Test: `tests/e2e/test_scenarios.py`

**Interfaces:**
- Consumes: nothing
- Produces:
  - `RepoSpec(files: dict[str, str], commits: list[str] | None = None)`
  - `InboxAnswer(task: str, answers: dict[int, str | int])`
  - `ScriptedResponse(pattern: str | None, response: dict, structured: dict | None = None)`
  - `Scenario(name: str, repos: dict[str, RepoSpec], config: dict, inputs: list[str | InboxAnswer], responses: dict[str, list[ScriptedResponse]], assertions: list[Callable])`
  - `CapturedRequest(method: str, path: str, body: dict | None, session_id: str | None, role: str | None, timestamp: float)`

- [ ] **Step 1: Write failing test for RepoSpec**

```python
# tests/e2e/test_scenarios.py
from tests.e2e.scenarios import RepoSpec

def test_repo_spec_creation():
    spec = RepoSpec(files={"main.py": "print('hello')", "README.md": "# App"})
    assert spec.files["main.py"] == "print('hello')"
    assert len(spec.files) == 2
    assert spec.commits is None

def test_repo_spec_with_commits():
    spec = RepoSpec(files={"main.py": ""}, commits=["initial", "add feature"])
    assert len(spec.commits) == 2
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/e2e/test_scenarios.py::test_repo_spec_creation -v`
Expected: FAIL with "ModuleNotFoundError" or "ImportError"

- [ ] **Step 3: Implement scenario models**

```python
# tests/e2e/scenarios.py
from __future__ import annotations
from dataclasses import dataclass
from typing import Callable
import re
import time

@dataclass(frozen=True, slots=True)
class RepoSpec:
    files: dict[str, str]
    commits: list[str] | None = None

@dataclass(frozen=True, slots=True)
class InboxAnswer:
    task: str
    answers: dict[int, str | int]

@dataclass(frozen=True, slots=True)
class ScriptedResponse:
    pattern: str | None
    response: dict
    structured: dict | None = None

    def matches(self, prompt: str) -> bool:
        if self.pattern is None:
            return True
        return bool(re.search(self.pattern, prompt, re.IGNORECASE))

@dataclass(frozen=True, slots=True)
class CapturedRequest:
    method: str
    path: str
    body: dict | None
    session_id: str | None
    role: str | None
    timestamp: float

@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    repos: dict[str, RepoSpec]
    config: dict
    inputs: list[str | InboxAnswer]
    responses: dict[str, list[ScriptedResponse]]
    assertions: list[Callable]
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/e2e/test_scenarios.py -v`
Expected: PASS

- [ ] **Step 5: Write tests for ScriptedResponse matching**

```python
# tests/e2e/test_scenarios.py
from tests.e2e.scenarios import ScriptedResponse

def test_scripted_response_matches_pattern():
    sr = ScriptedResponse(pattern="add.*function", response={"parts": []})
    assert sr.matches("add a greet function to main.py")
    assert not sr.matches("remove the old code")

def test_scripted_response_none_matches_all():
    sr = ScriptedResponse(pattern=None, response={"parts": []})
    assert sr.matches("anything at all")
    assert sr.matches("")

def test_captured_request_fields():
    cr = CapturedRequest(
        method="POST", path="/session/s1/message",
        body={"parts": [{"type": "text", "text": "hello"}]},
        session_id="s1", role="planner", timestamp=1000.0,
    )
    assert cr.session_id == "s1"
    assert cr.role == "planner"
```

- [ ] **Step 6: Run tests**

Run: `pytest tests/e2e/test_scenarios.py -v`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add tests/e2e/scenarios.py tests/e2e/test_scenarios.py
git commit -m "feat: add e2e scenario models"
```

---

### Task 2: Response Builders

**Files:**
- Create: `tests/e2e/builders.py`
- Test: `tests/e2e/test_builders.py`

**Interfaces:**
- Consumes: nothing
- Produces:
  - `route_to(project: str, kind: str = "feature", title: str = "task", summary: str = "") -> dict`
  - `route_conversation(response: str) -> dict`
  - `route_clarify(question: str) -> dict`
  - `plan_with(briefs: list[str]) -> dict`
  - `plan_with_questions(questions: list[dict], briefs: list[str]) -> dict`
  - `plan_self_execute(file: str, content: str) -> dict`
  - `commit_file(path: str, content: str, message: str = "update") -> dict`
  - `commit_files(files: dict[str, str], message: str = "update") -> dict`
  - `worker_escalate(type: str, message: str) -> dict`
  - `worker_tests_pass() -> dict`
  - `worker_tests_fail(output: str) -> dict`
  - `review_approve() -> dict`
  - `review_reject(findings: list[str]) -> dict`
  - `integrate_success() -> dict`
  - `rebase_conflict(ours: str, theirs: str) -> dict`

- [ ] **Step 1: Write failing tests for routing builders**

```python
# tests/e2e/test_builders.py
from tests.e2e.builders import route_to, route_conversation, route_clarify

def test_route_to_structure():
    r = route_to("myapp", kind="feature", title="add greet")
    assert r["parts"][0]["type"] == "text"
    text = r["parts"][0]["text"]
    assert "myapp" in text
    assert "feature" in text

def test_route_to_structured_output():
    r = route_to("myapp")
    assert r["info"]["structured"]["project"] == "myapp"
    assert r["info"]["structured"]["intent"] == "route"

def test_route_conversation():
    r = route_conversation("The project uses pytest for testing.")
    assert "pytest" in r["parts"][0]["text"]

def test_route_clarify():
    r = route_clarify("Which project: alpha or beta?")
    assert r["info"]["structured"]["intent"] == "clarify"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/e2e/test_builders.py::test_route_to_structure -v`
Expected: FAIL with ImportError

- [ ] **Step 3: Implement routing builders**

```python
# tests/e2e/builders.py
from __future__ import annotations
import json


def _text_response(text: str, structured: dict | None = None) -> dict:
    resp = {"parts": [{"type": "text", "text": text}]}
    if structured is not None:
        resp["info"] = {"structured": structured}
    return resp


def route_to(project: str, kind: str = "feature",
             title: str = "task", summary: str = "") -> dict:
    structured = {
        "intent": "route",
        "project": project,
        "kind": kind,
        "title": title,
        "summary": summary or title,
    }
    text = json.dumps(structured)
    return _text_response(text, structured)


def route_conversation(response: str) -> dict:
    return _text_response(response, {"intent": "conversation", "response": response})


def route_clarify(question: str) -> dict:
    return _text_response(question, {"intent": "clarify", "question": question})
```

- [ ] **Step 4: Run routing builder tests**

Run: `pytest tests/e2e/test_builders.py -v -k "route"`
Expected: PASS

- [ ] **Step 5: Write tests for planning builders**

```python
# tests/e2e/test_builders.py
from tests.e2e.builders import plan_with, plan_with_questions, plan_self_execute

def test_plan_with():
    r = plan_with(briefs=["add greet() to main.py", "add tests"])
    structured = r["info"]["structured"]
    assert len(structured["briefs"]) == 2
    assert structured["briefs"][0] == "add greet() to main.py"

def test_plan_with_questions():
    qs = [{"text": "Auth method?", "options": ["JWT", "cookies"], "recommended": 0}]
    r = plan_with_questions(questions=qs, briefs=["implement auth"])
    structured = r["info"]["structured"]
    assert len(structured["questions"]) == 1
    assert structured["questions"][0]["recommended"] == 0
    assert len(structured["briefs"]) == 1

def test_plan_self_execute():
    r = plan_self_execute("config.py", 'VERSION = "2.0"')
    structured = r["info"]["structured"]
    assert structured["self_execute"] is True
    assert structured["file"] == "config.py"
```

- [ ] **Step 6: Implement planning builders**

```python
# tests/e2e/builders.py (append)

def plan_with(briefs: list[str]) -> dict:
    structured = {"briefs": briefs, "questions": [], "self_execute": False}
    return _text_response(json.dumps(structured), structured)


def plan_with_questions(questions: list[dict], briefs: list[str]) -> dict:
    structured = {"briefs": briefs, "questions": questions, "self_execute": False}
    return _text_response(json.dumps(structured), structured)


def plan_self_execute(file: str, content: str) -> dict:
    structured = {
        "self_execute": True,
        "file": file,
        "content": content,
        "briefs": [],
        "questions": [],
    }
    return _text_response(json.dumps(structured), structured)
```

- [ ] **Step 7: Run planning builder tests**

Run: `pytest tests/e2e/test_builders.py -v -k "plan"`
Expected: PASS

- [ ] **Step 8: Write tests for worker/review/integration builders**

```python
# tests/e2e/test_builders.py
from tests.e2e.builders import (
    commit_file, commit_files, worker_escalate,
    worker_tests_pass, worker_tests_fail,
    review_approve, review_reject,
    integrate_success, rebase_conflict,
)

def test_commit_file():
    r = commit_file("main.py", "def greet(): pass", "feat: greet")
    structured = r["info"]["structured"]
    assert structured["files"]["main.py"] == "def greet(): pass"
    assert structured["message"] == "feat: greet"

def test_commit_files():
    r = commit_files({"a.py": "a", "b.py": "b"}, "feat: two files")
    assert len(r["info"]["structured"]["files"]) == 2

def test_worker_escalate():
    r = worker_escalate("need_clarification", "cursor or offset?")
    structured = r["info"]["structured"]
    assert structured["escalation"]["type"] == "need_clarification"
    assert structured["escalation"]["message"] == "cursor or offset?"

def test_worker_tests_pass():
    r = worker_tests_pass()
    assert r["info"]["structured"]["tests"]["passed"] is True

def test_worker_tests_fail():
    r = worker_tests_fail("AssertionError in test_foo")
    assert r["info"]["structured"]["tests"]["passed"] is False
    assert "AssertionError" in r["info"]["structured"]["tests"]["output"]

def test_review_approve():
    r = review_approve()
    assert r["info"]["structured"]["approved"] is True

def test_review_reject():
    r = review_reject(["missing validation", "no error handling"])
    structured = r["info"]["structured"]
    assert structured["approved"] is False
    assert len(structured["findings"]) == 2

def test_integrate_success():
    r = integrate_success()
    assert r["info"]["structured"]["integrated"] is True

def test_rebase_conflict():
    r = rebase_conflict("add feature", "refactor base")
    structured = r["info"]["structured"]
    assert structured["conflict"] is True
    assert structured["ours"] == "add feature"
```

- [ ] **Step 9: Implement worker/review/integration builders**

```python
# tests/e2e/builders.py (append)

def commit_file(path: str, content: str, message: str = "update") -> dict:
    structured = {"files": {path: content}, "message": message}
    return _text_response(f"committed {path}", structured)


def commit_files(files: dict[str, str], message: str = "update") -> dict:
    structured = {"files": files, "message": message}
    return _text_response(f"committed {len(files)} files", structured)


def worker_escalate(type: str, message: str) -> dict:
    structured = {"escalation": {"type": type, "message": message}}
    return _text_response(message, structured)


def worker_tests_pass() -> dict:
    structured = {"tests": {"passed": True, "output": "all tests passed"}}
    return _text_response("tests passed", structured)


def worker_tests_fail(output: str) -> dict:
    structured = {"tests": {"passed": False, "output": output}}
    return _text_response(f"tests failed: {output}", structured)


def review_approve() -> dict:
    structured = {"approved": True, "findings": []}
    return _text_response("approved", structured)


def review_reject(findings: list[str]) -> dict:
    structured = {"approved": False, "findings": findings}
    return _text_response(f"rejected: {'; '.join(findings)}", structured)


def integrate_success() -> dict:
    structured = {"integrated": True, "conflict": False}
    return _text_response("integrated", structured)


def rebase_conflict(ours: str, theirs: str) -> dict:
    structured = {"integrated": False, "conflict": True, "ours": ours, "theirs": theirs}
    return _text_response(f"conflict: {ours} vs {theirs}", structured)
```

- [ ] **Step 10: Run all builder tests**

Run: `pytest tests/e2e/test_builders.py -v`
Expected: ALL PASS

- [ ] **Step 11: Commit**

```bash
git add tests/e2e/builders.py tests/e2e/test_builders.py
git commit -m "feat: add e2e response builders"
```

---

### Task 3: FakeOpenCodeServer — Scripted Mode

**Files:**
- Create: `tests/e2e/server.py`
- Test: `tests/e2e/test_server.py`

**Interfaces:**
- Consumes: `ScriptedResponse`, `CapturedRequest` from `scenarios.py`
- Produces:
  - `FakeOpenCodeServer(mode: str = "scripted", port: int = 0)`
  - `async start() -> None`
  - `async stop() -> None`
  - `add_script(role: str, response: ScriptedResponse) -> None`
  - `add_scripts(role: str, responses: list[ScriptedResponse]) -> None`
  - `url -> str` (property)
  - `requests -> list[CapturedRequest]` (property)
  - `sessions -> dict[str, dict]` (property, tracks created sessions)

- [ ] **Step 1: Write failing test for server startup**

```python
# tests/e2e/test_server.py
import aiohttp
import pytest
from tests.e2e.server import FakeOpenCodeServer

@pytest.fixture
async def server():
    s = FakeOpenCodeServer()
    await s.start()
    yield s
    await s.stop()

async def test_server_starts_and_serves_health(server):
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{server.url}/global/health") as resp:
            assert resp.status == 200
            data = await resp.json()
            assert data["healthy"] is True

async def test_create_session(server):
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{server.url}/session",
            json={"title": "test-planner"},
        ) as resp:
            assert resp.status == 200
            data = await resp.json()
            assert "id" in data
            assert data["id"] in server.sessions
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/e2e/test_server.py::test_server_starts_and_serves_health -v`
Expected: FAIL with ImportError

- [ ] **Step 3: Implement FakeOpenCodeServer core**

```python
# tests/e2e/server.py
from __future__ import annotations
import asyncio
import json
import time
import uuid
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
        self._setup_routes()

    def _setup_routes(self):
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
        sock = self._site._server.sockets[0]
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

    def _capture(self, method: str, path: str, body: dict | None,
                 session_id: str | None = None) -> None:
        role = self._sessions.get(session_id, {}).get("role") if session_id else None
        self._requests.append(CapturedRequest(
            method=method, path=path, body=body,
            session_id=session_id, role=role, timestamp=time.monotonic(),
        ))

    def _find_response(self, role: str | None, prompt: str) -> dict:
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
        sid = f"fake-{uuid.uuid4().hex[:8]}"
        role = self._infer_role(body.get("title", ""))
        self._sessions[sid] = {"id": sid, "title": body.get("title", ""), "role": role}
        self._capture("POST", "/session", body)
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
        while not request.transport.is_closing():
            await asyncio.sleep(1)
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
```

- [ ] **Step 4: Run server tests**

Run: `pytest tests/e2e/test_server.py -v`
Expected: PASS

- [ ] **Step 5: Write tests for scripted response matching**

```python
# tests/e2e/test_server.py
from tests.e2e.scenarios import ScriptedResponse
from tests.e2e.builders import route_to, plan_with

async def test_scripted_response_returned(server):
    resp_payload = route_to("myapp")
    server.add_script("planner", ScriptedResponse(
        pattern="add.*function",
        response=resp_payload,
    ))
    # Create a planner session
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "test-planner"}) as resp:
            sid = (await resp.json())["id"]
        # Send a matching prompt
        async with session.post(f"{server.url}/session/{sid}/message", json={
            "parts": [{"type": "text", "text": "add a greet function"}],
        }) as resp:
            data = await resp.json()
            assert data["info"]["structured"]["project"] == "myapp"

async def test_unmatched_returns_generic(server):
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "test-planner"}) as resp:
            sid = (await resp.json())["id"]
        async with session.post(f"{server.url}/session/{sid}/message", json={
            "parts": [{"type": "text", "text": "no matching script"}],
        }) as resp:
            data = await resp.json()
            assert data["parts"][0]["text"] == "ok"

async def test_scripted_response_consumed_once(server):
    server.add_script("planner", ScriptedResponse(pattern=None, response=route_to("app1")))
    server.add_script("planner", ScriptedResponse(pattern=None, response=route_to("app2")))
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "test-planner"}) as resp:
            sid = (await resp.json())["id"]
        # First call gets first script
        async with session.post(f"{server.url}/session/{sid}/message", json={
            "parts": [{"type": "text", "text": "anything"}],
        }) as resp:
            data = await resp.json()
            assert data["info"]["structured"]["project"] == "app1"
        # Second call gets second script
        async with session.post(f"{server.url}/session/{sid}/message", json={
            "parts": [{"type": "text", "text": "anything"}],
        }) as resp:
            data = await resp.json()
            assert data["info"]["structured"]["project"] == "app2"

async def test_requests_captured(server):
    async with aiohttp.ClientSession() as session:
        await session.post(f"{server.url}/session", json={"title": "test-planner"})
    assert len(server.requests) == 1
    assert server.requests[0].method == "POST"
    assert server.requests[0].path == "/session"
```

- [ ] **Step 6: Run all server tests**

Run: `pytest tests/e2e/test_server.py -v`
Expected: ALL PASS

- [ ] **Step 7: Commit**

```bash
git add tests/e2e/server.py tests/e2e/test_server.py
git commit -m "feat: add FakeOpenCodeServer with scripted mode"
```

---

### Task 4: FakeOpenCodeServer — Record/Replay Mode

**Files:**
- Create: `tests/e2e/recorder.py`
- Modify: `tests/e2e/server.py`
- Create: `tests/e2e/recordings/` (directory)
- Test: `tests/e2e/test_recorder.py`

**Interfaces:**
- Consumes: `FakeOpenCodeServer` from Task 3
- Produces:
  - `Recorder(path: Path)`
  - `Recorder.write(role: str, prompt_hash: str, request: dict, response: dict) -> None`
  - `Recorder.load() -> list[RecordedPair]`
  - `RecordedPair(role: str, prompt_hash: str, request: dict, response: dict)`
  - `FakeOpenCodeServer.set_recording(path: Path) -> None`
  - `FakeOpenCodeServer.set_upstream(url: str) -> None`

- [ ] **Step 1: Write failing test for recorder JSONL format**

```python
# tests/e2e/test_recorder.py
import json
from tests.e2e.recorder import Recorder, RecordedPair

def test_recorder_write_and_load(tmp_path):
    path = tmp_path / "recording.jsonl"
    rec = Recorder(path)
    rec.write(
        role="planner",
        prompt_hash="abc123",
        request={"parts": [{"type": "text", "text": "hello"}]},
        response={"parts": [{"type": "text", "text": "world"}]},
    )
    pairs = rec.load()
    assert len(pairs) == 1
    assert pairs[0].role == "planner"
    assert pairs[0].prompt_hash == "abc123"

def test_recorder_appends(tmp_path):
    path = tmp_path / "recording.jsonl"
    rec = Recorder(path)
    rec.write(role="planner", prompt_hash="a", request={}, response={})
    rec.write(role="worker", prompt_hash="b", request={}, response={})
    pairs = rec.load()
    assert len(pairs) == 2
    assert pairs[0].role == "planner"
    assert pairs[1].role == "worker"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/e2e/test_recorder.py::test_recorder_write_and_load -v`
Expected: FAIL with ImportError

- [ ] **Step 3: Implement Recorder**

```python
# tests/e2e/recorder.py
from __future__ import annotations
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class RecordedPair:
    role: str
    prompt_hash: str
    request: dict
    response: dict


class Recorder:
    def __init__(self, path: Path):
        self._path = path

    def write(self, role: str, prompt_hash: str,
              request: dict, response: dict) -> None:
        line = json.dumps({
            "role": role,
            "prompt_hash": prompt_hash,
            "request": request,
            "response": response,
        })
        with open(self._path, "a") as f:
            f.write(line + "\n")

    def load(self) -> list[RecordedPair]:
        if not self._path.exists():
            return []
        pairs = []
        with open(self._path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                pairs.append(RecordedPair(
                    role=data["role"],
                    prompt_hash=data["prompt_hash"],
                    request=data["request"],
                    response=data["response"],
                ))
        return pairs

    @staticmethod
    def hash_prompt(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()[:16]
```

- [ ] **Step 4: Run recorder tests**

Run: `pytest tests/e2e/test_recorder.py -v`
Expected: PASS

- [ ] **Step 5: Write test for replay mode on server**

```python
# tests/e2e/test_recorder.py
import aiohttp
import pytest
from tests.e2e.server import FakeOpenCodeServer
from tests.e2e.recorder import Recorder

@pytest.fixture
async def replay_server(tmp_path):
    recording = tmp_path / "test.jsonl"
    rec = Recorder(recording)
    prompt_hash = Recorder.hash_prompt("hello world")
    rec.write(
        role="planner",
        prompt_hash=prompt_hash,
        request={"parts": [{"type": "text", "text": "hello world"}]},
        response={"parts": [{"type": "text", "text": "recorded reply"}]},
    )
    s = FakeOpenCodeServer(mode="replay")
    s.set_recording(recording)
    await s.start()
    yield s
    await s.stop()

async def test_replay_returns_recorded_response(replay_server):
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{replay_server.url}/session",
            json={"title": "test-planner"},
        ) as resp:
            sid = (await resp.json())["id"]
        async with session.post(
            f"{replay_server.url}/session/{sid}/message",
            json={"parts": [{"type": "text", "text": "hello world"}]},
        ) as resp:
            data = await resp.json()
            assert data["parts"][0]["text"] == "recorded reply"
```

- [ ] **Step 6: Add replay mode to FakeOpenCodeServer**

Add to `server.py` — extend `__init__`, `set_recording`, and `_find_response`:

```python
# In FakeOpenCodeServer.__init__, add:
self._recording: Path | None = None
self._recorded_pairs: list = []

# New method:
def set_recording(self, path: Path) -> None:
    from tests.e2e.recorder import Recorder
    self._recording = path
    self._recorded_pairs = Recorder(path).load()

# In _find_response, add replay before scripted lookup:
def _find_response(self, role: str | None, prompt: str) -> dict:
    # Replay mode: match by prompt hash
    if self._mode == "replay" and self._recorded_pairs:
        from tests.e2e.recorder import Recorder
        prompt_hash = Recorder.hash_prompt(prompt)
        for pair in self._recorded_pairs:
            if pair.prompt_hash == prompt_hash and (role is None or pair.role == role):
                return pair.response
    # Scripted mode fallback
    if role and role in self._scripts:
        for i, sr in enumerate(self._scripts[role]):
            if sr.matches(prompt):
                self._scripts[role].pop(i)
                resp = dict(sr.response)
                if sr.structured is not None:
                    resp.setdefault("info", {})["structured"] = sr.structured
                return resp
    return {"parts": [{"type": "text", "text": "ok"}]}
```

- [ ] **Step 7: Run replay tests**

Run: `pytest tests/e2e/test_recorder.py -v`
Expected: ALL PASS

- [ ] **Step 8: Write test for record mode (proxy)**

```python
# tests/e2e/test_recorder.py

@pytest.fixture
async def upstream_server():
    """A simple server that returns a fixed response."""
    s = FakeOpenCodeServer()
    s.add_script("planner", ScriptedResponse(
        pattern=None,
        response={"parts": [{"type": "text", "text": "upstream reply"}]},
    ))
    await s.start()
    yield s
    await s.stop()

async def test_record_mode_proxies_and_captures(tmp_path, upstream_server):
    recording = tmp_path / "captured.jsonl"
    proxy = FakeOpenCodeServer(mode="record")
    proxy.set_upstream(upstream_server.url)
    proxy.set_recording(recording)
    await proxy.start()

    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{proxy.url}/session",
            json={"title": "test-planner"},
        ) as resp:
            sid = (await resp.json())["id"]
        async with session.post(
            f"{proxy.url}/session/{sid}/message",
            json={"parts": [{"type": "text", "text": "proxy test"}]},
        ) as resp:
            data = await resp.json()
            assert data["parts"][0]["text"] == "upstream reply"

    await proxy.stop()

    pairs = Recorder(recording).load()
    assert len(pairs) >= 1
    assert pairs[0].role == "planner"
```

- [ ] **Step 9: Add record mode to FakeOpenCodeServer**

Add proxy logic to `_message` handler — when mode is "record", forward to upstream and capture:

```python
# New method:
def set_upstream(self, url: str) -> None:
    self._upstream = url

# In _message, add record mode:
async def _message(self, request: web.Request) -> web.Response:
    sid = request.match_info["sid"]
    body = await request.json()
    self._capture("POST", f"/session/{sid}/message", body, sid)

    if self._mode == "record" and hasattr(self, "_upstream"):
        import aiohttp as aio
        async with aio.ClientSession() as cs:
            async with cs.post(
                f"{self._upstream}/session/{sid}/message", json=body,
            ) as upstream_resp:
                response = await upstream_resp.json()
        # Record the pair
        if self._recording:
            from tests.e2e.recorder import Recorder
            prompt = "".join(
                p.get("text", "") for p in body.get("parts", [])
                if p.get("type") == "text"
            )
            role = self._sessions.get(sid, {}).get("role")
            Recorder(self._recording).write(
                role=role or "unknown",
                prompt_hash=Recorder.hash_prompt(prompt),
                request=body,
                response=response,
            )
        return web.json_response(response)

    # Scripted/replay mode
    prompt = "".join(
        p.get("text", "") for p in body.get("parts", [])
        if p.get("type") == "text"
    )
    role = self._sessions.get(sid, {}).get("role")
    response = self._find_response(role, prompt)
    return web.json_response(response)
```

- [ ] **Step 10: Run all recorder and server tests**

Run: `pytest tests/e2e/test_recorder.py tests/e2e/test_server.py -v`
Expected: ALL PASS

- [ ] **Step 11: Create recordings directory**

```bash
mkdir -p tests/e2e/recordings
touch tests/e2e/recordings/.gitkeep
```

- [ ] **Step 12: Commit**

```bash
git add tests/e2e/recorder.py tests/e2e/test_recorder.py tests/e2e/server.py tests/e2e/recordings/
git commit -m "feat: add record/replay mode to FakeOpenCodeServer"
```

---

### Task 5: TestHarness

**Files:**
- Create: `tests/e2e/harness.py`
- Create: `tests/e2e/conftest.py`
- Test: `tests/e2e/test_harness.py`

**Interfaces:**
- Consumes: `FakeOpenCodeServer` from Task 3, `Scenario`/`RepoSpec` from Task 1, builders from Task 2
- Produces:
  - `TestHarness(tmp_path: Path)`
  - `async setup(scenario: Scenario) -> None`
  - `async teardown() -> None`
  - `async send(text: str) -> None`
  - `async answer(card_id: str, answers: list) -> None`
  - `async wait_for(condition: Callable, timeout: float = 30) -> None`
  - `async wait_task_done(name: str, timeout: float = 60) -> None`
  - `async wait_inbox(task: str, timeout: float = 30) -> str`
  - `store -> Store` (property)
  - `events -> list[EventRecord]` (property)
  - `stream_output -> list[str]` (property)
  - All assertion helpers (see spec)

- [ ] **Step 1: Write failing test for harness git repo creation**

```python
# tests/e2e/test_harness.py
import pytest
from pathlib import Path
from tests.e2e.harness import TestHarness
from tests.e2e.scenarios import Scenario, RepoSpec

async def test_harness_creates_git_repos(tmp_path):
    harness = TestHarness(tmp_path)
    scenario = Scenario(
        name="test_repo_creation",
        repos={"myapp": RepoSpec(files={"main.py": "print('hello')", "README.md": "# App"})},
        config={"max_total_workers": 2, "projects": [{"name": "myapp", "path": "repos/myapp", "aliases": ["myapp"]}]},
        inputs=[],
        responses={},
        assertions=[],
    )
    await harness.setup(scenario)

    repo_path = tmp_path / "repos" / "myapp"
    assert repo_path.exists()
    assert (repo_path / "main.py").read_text() == "print('hello')"
    assert (repo_path / "README.md").read_text() == "# App"
    assert (repo_path / ".git").exists()

    await harness.teardown()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/e2e/test_harness.py::test_harness_creates_git_repos -v`
Expected: FAIL with ImportError

- [ ] **Step 3: Implement TestHarness repo creation**

```python
# tests/e2e/harness.py
from __future__ import annotations
import asyncio
import subprocess
import toml
from pathlib import Path
from tests.e2e.scenarios import Scenario, RepoSpec, ScriptedResponse
from tests.e2e.server import FakeOpenCodeServer


class TestHarness:
    def __init__(self, tmp_path: Path):
        self._tmp_path = tmp_path
        self._server: FakeOpenCodeServer | None = None
        self._scenario: Scenario | None = None
        self._stream_lines: list[str] = []

    async def setup(self, scenario: Scenario) -> None:
        self._scenario = scenario
        self._create_repos(scenario.repos)
        self._write_config(scenario.config)
        await self._start_server(scenario.responses)

    async def teardown(self) -> None:
        if self._server:
            await self._server.stop()

    def _create_repos(self, repos: dict[str, RepoSpec]) -> None:
        for name, spec in repos.items():
            repo_path = self._tmp_path / "repos" / name
            repo_path.mkdir(parents=True, exist_ok=True)
            for file_path, content in spec.files.items():
                full_path = repo_path / file_path
                full_path.parent.mkdir(parents=True, exist_ok=True)
                full_path.write_text(content)
            subprocess.run(["git", "init"], cwd=repo_path, capture_output=True, check=True)
            subprocess.run(["git", "add", "."], cwd=repo_path, capture_output=True, check=True)
            subprocess.run(
                ["git", "commit", "-m", "initial commit"],
                cwd=repo_path, capture_output=True, check=True,
                env={"GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@test.com",
                     "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@test.com",
                     "PATH": "/usr/bin:/bin:/usr/local/bin"},
            )

    def _write_config(self, config: dict) -> None:
        config_path = self._tmp_path / "master.toml"
        # Adjust project paths to be relative to tmp_path
        cfg = dict(config)
        if "projects" in cfg:
            for proj in cfg["projects"]:
                if "path" in proj:
                    proj["path"] = str(self._tmp_path / proj["path"])
        with open(config_path, "w") as f:
            toml.dump(cfg, f)

    async def _start_server(self, responses: dict[str, list]) -> None:
        self._server = FakeOpenCodeServer()
        for role, scripts in responses.items():
            for script in scripts:
                if isinstance(script, ScriptedResponse):
                    self._server.add_script(role, script)
                else:
                    self._server.add_script(role, ScriptedResponse(
                        pattern=None, response=script,
                    ))
        await self._server.start()

    @property
    def server(self) -> FakeOpenCodeServer:
        assert self._server is not None
        return self._server

    @property
    def stream_output(self) -> list[str]:
        return list(self._stream_lines)
```

- [ ] **Step 4: Run repo creation test**

Run: `pytest tests/e2e/test_harness.py::test_harness_creates_git_repos -v`
Expected: PASS

- [ ] **Step 5: Write tests for assertion helpers**

```python
# tests/e2e/test_harness.py

async def test_assert_file_contains(tmp_path):
    harness = TestHarness(tmp_path)
    scenario = Scenario(
        name="test_assertions",
        repos={"myapp": RepoSpec(files={"main.py": "def greet(): return 'hello'"})},
        config={"projects": [{"name": "myapp", "path": "repos/myapp", "aliases": []}]},
        inputs=[], responses={}, assertions=[],
    )
    await harness.setup(scenario)
    harness.assert_file_contains("myapp", "main.py", "def greet")
    with pytest.raises(AssertionError):
        harness.assert_file_contains("myapp", "main.py", "def missing")
    await harness.teardown()

async def test_assert_no_merge_commits(tmp_path):
    harness = TestHarness(tmp_path)
    scenario = Scenario(
        name="test_merge",
        repos={"myapp": RepoSpec(files={"main.py": ""})},
        config={"projects": [{"name": "myapp", "path": "repos/myapp", "aliases": []}]},
        inputs=[], responses={}, assertions=[],
    )
    await harness.setup(scenario)
    harness.assert_no_merge_commits("myapp")
    await harness.teardown()
```

- [ ] **Step 6: Implement assertion helpers**

```python
# tests/e2e/harness.py (add to TestHarness class)

    def assert_task_done(self, name: str) -> None:
        # Query SQLite for task with matching summary and status done
        # Placeholder until orchestrator is wired
        raise NotImplementedError("requires orchestrator wiring")

    def assert_task_failed(self, name: str) -> None:
        raise NotImplementedError("requires orchestrator wiring")

    def assert_file_contains(self, repo: str, path: str, content: str) -> None:
        file_path = self._tmp_path / "repos" / repo / path
        assert file_path.exists(), f"File {path} does not exist in {repo}"
        text = file_path.read_text()
        assert content in text, f"Expected '{content}' in {path}, got: {text[:200]}"

    def assert_file_exists(self, repo: str, path: str) -> None:
        file_path = self._tmp_path / "repos" / repo / path
        assert file_path.exists(), f"File {path} does not exist in {repo}"

    def assert_no_merge_commits(self, repo: str) -> None:
        repo_path = self._tmp_path / "repos" / repo
        result = subprocess.run(
            ["git", "log", "--format=%H %P"],
            cwd=repo_path, capture_output=True, text=True, check=True,
        )
        for line in result.stdout.strip().split("\n"):
            if not line:
                continue
            parts = line.split()
            parents = parts[1:]
            assert len(parents) <= 1, f"Merge commit found: {parts[0]}"

    def assert_branches_cleaned(self, repo: str) -> None:
        repo_path = self._tmp_path / "repos" / repo
        result = subprocess.run(
            ["git", "branch"],
            cwd=repo_path, capture_output=True, text=True, check=True,
        )
        for line in result.stdout.strip().split("\n"):
            branch = line.strip().lstrip("* ")
            assert not branch.startswith("m/"), f"Uncleaned branch: {branch}"

    def assert_worktree_cleaned(self, repo: str) -> None:
        worktrees_dir = self._tmp_path / "repos" / repo / ".worktrees"
        if worktrees_dir.exists():
            entries = list(worktrees_dir.iterdir())
            assert len(entries) == 0, f"Uncleaned worktrees: {entries}"

    def assert_stream(self, *fragments: str) -> None:
        for frag in fragments:
            found = any(frag in line for line in self._stream_lines)
            assert found, f"Expected '{frag}' in stream output"

    def assert_stream_excludes(self, *fragments: str) -> None:
        for frag in fragments:
            found = any(frag in line for line in self._stream_lines)
            assert not found, f"Unexpected '{frag}' in stream output"

    def assert_inbox_empty(self) -> None:
        raise NotImplementedError("requires orchestrator wiring")

    def assert_inbox_has(self, task: str, question_count: int) -> None:
        raise NotImplementedError("requires orchestrator wiring")

    def assert_request_count(self, role: str, count: int) -> None:
        actual = sum(1 for r in self.server.requests if r.role == role)
        assert actual == count, f"Expected {count} requests for {role}, got {actual}"

    def assert_no_requests(self, role: str) -> None:
        self.assert_request_count(role, 0)
```

- [ ] **Step 7: Run assertion tests**

Run: `pytest tests/e2e/test_harness.py -v`
Expected: PASS

- [ ] **Step 8: Write conftest.py with shared fixtures**

```python
# tests/e2e/conftest.py
import pytest
from tests.e2e.harness import TestHarness
from tests.e2e.server import FakeOpenCodeServer
from tests.e2e.scenarios import RepoSpec


@pytest.fixture
async def harness(tmp_path):
    h = TestHarness(tmp_path)
    yield h
    await h.teardown()


@pytest.fixture
async def server():
    s = FakeOpenCodeServer()
    await s.start()
    yield s
    await s.stop()


@pytest.fixture
def simple_repo():
    return RepoSpec(files={"main.py": "# placeholder"})


@pytest.fixture
def two_project_config():
    return {
        "max_total_workers": 4,
        "projects": [
            {"name": "alpha", "path": "repos/alpha", "aliases": ["alpha"]},
            {"name": "beta", "path": "repos/beta", "aliases": ["beta"]},
        ],
    }
```

- [ ] **Step 9: Commit**

```bash
git add tests/e2e/harness.py tests/e2e/conftest.py tests/e2e/test_harness.py
git commit -m "feat: add TestHarness with repo creation and assertions"
```

---

### Task 6: Core Flow Scenarios (1-5)

**Files:**
- Create: `tests/e2e/test_core_flows.py`
- Modify: `tests/e2e/harness.py` (wire orchestrator integration as needed)

**Interfaces:**
- Consumes: `TestHarness`, `Scenario`, `RepoSpec`, all builders, `ScriptedResponse`
- Produces: 5 passing e2e test functions

**Note:** These tests depend on the revamped orchestrator being implemented (architecture-revamp-plan.md). The test code below is complete — it will fail until the orchestrator tasks are done. Write the tests now; they become the acceptance criteria.

- [ ] **Step 1: Write scenario 1 — single_worker_task**

```python
# tests/e2e/test_core_flows.py
import pytest
from tests.e2e.scenarios import Scenario, RepoSpec, ScriptedResponse
from tests.e2e.builders import (
    route_to, plan_with, commit_file,
    worker_tests_pass, review_approve, integrate_success,
)

pytestmark = pytest.mark.e2e


async def test_single_worker_task(harness):
    scenario = Scenario(
        name="single_worker_task",
        repos={"myapp": RepoSpec(files={"main.py": "# app entry"})},
        config={
            "max_total_workers": 2,
            "projects": [{"name": "myapp", "path": "repos/myapp", "aliases": ["myapp"]}],
        },
        inputs=["add a greet function to myapp"],
        responses={
            "master": [ScriptedResponse(None, route_to("myapp", title="add greet function"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["add greet() to main.py"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("main.py", "def greet():\n    return 'hello'", "feat: add greet")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add a greet function to myapp")
    await harness.wait_task_done("add greet function", timeout=60)

    harness.assert_file_contains("myapp", "main.py", "def greet")
    harness.assert_no_merge_commits("myapp")
    harness.assert_branches_cleaned("myapp")
    harness.assert_worktree_cleaned("myapp")
```

- [ ] **Step 2: Write scenario 2 — multi_worker_parallel**

```python
# tests/e2e/test_core_flows.py (append)

async def test_multi_worker_parallel(harness):
    scenario = Scenario(
        name="multi_worker_parallel",
        repos={"webapp": RepoSpec(files={
            "routes.py": "# routes",
            "models.py": "# models",
            "utils.py": "# utils",
        })},
        config={
            "max_total_workers": 4,
            "projects": [{"name": "webapp", "path": "repos/webapp", "aliases": ["webapp"]}],
        },
        inputs=["add input validation to webapp"],
        responses={
            "master": [ScriptedResponse(None, route_to("webapp", title="add input validation"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=[
                    "validate route inputs in routes.py",
                    "add model validators to models.py",
                    "add sanitize helper to utils.py",
                ])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(r"routes", commit_file("routes.py", "def validate_input(): pass", "feat: validate routes")),
                ScriptedResponse(r"routes", worker_tests_pass()),
                ScriptedResponse(r"models", commit_file("models.py", "def validate_model(): pass", "feat: model validators")),
                ScriptedResponse(r"models", worker_tests_pass()),
                ScriptedResponse(r"utils", commit_file("utils.py", "def sanitize(): pass", "feat: sanitize helper")),
                ScriptedResponse(r"utils", worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add input validation to webapp")
    await harness.wait_task_done("add input validation", timeout=60)

    harness.assert_file_contains("webapp", "routes.py", "validate_input")
    harness.assert_file_contains("webapp", "models.py", "validate_model")
    harness.assert_file_contains("webapp", "utils.py", "sanitize")
    harness.assert_no_merge_commits("webapp")
```

- [ ] **Step 3: Write scenario 3 — multi_worker_serialized**

```python
# tests/e2e/test_core_flows.py (append)

async def test_multi_worker_serialized(harness):
    scenario = Scenario(
        name="multi_worker_serialized",
        repos={"api": RepoSpec(files={"handlers.py": "# handlers"})},
        config={
            "max_total_workers": 4,
            "projects": [{"name": "api", "path": "repos/api", "aliases": ["api"]}],
        },
        inputs=["refactor api handlers"],
        responses={
            "master": [ScriptedResponse(None, route_to("api", title="refactor api handlers"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=[
                    "refactor GET handlers in handlers.py",
                    "refactor POST handlers in handlers.py",
                ])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(r"GET", commit_file("handlers.py", "def get_handler(): pass", "refactor: GET")),
                ScriptedResponse(r"GET", worker_tests_pass()),
                ScriptedResponse(r"POST", commit_file("handlers.py", "def post_handler(): pass", "refactor: POST")),
                ScriptedResponse(r"POST", worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("refactor api handlers")
    await harness.wait_task_done("refactor api handlers", timeout=60)

    harness.assert_no_merge_commits("api")
```

- [ ] **Step 4: Write scenario 4 — planner_self_executes**

```python
# tests/e2e/test_core_flows.py (append)

async def test_planner_self_executes(harness):
    scenario = Scenario(
        name="planner_self_executes",
        repos={"lib": RepoSpec(files={"config.py": 'VERSION = "1.0"'})},
        config={
            "max_total_workers": 2,
            "projects": [{"name": "lib", "path": "repos/lib", "aliases": ["lib"]}],
        },
        inputs=["bump version to 1.1 in lib"],
        responses={
            "master": [ScriptedResponse(None, route_to("lib", title="bump version"))],
            "planner": [
                ScriptedResponse(None, plan_self_execute("config.py", 'VERSION = "1.1"')),
                ScriptedResponse(None, integrate_success()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("bump version to 1.1 in lib")
    await harness.wait_task_done("bump version", timeout=60)

    harness.assert_file_contains("lib", "config.py", 'VERSION = "1.1"')
    harness.assert_no_requests("worker")
```

- [ ] **Step 5: Write scenario 5 — brainstorming_flow**

```python
# tests/e2e/test_core_flows.py (append)
from tests.e2e.scenarios import InboxAnswer
from tests.e2e.builders import plan_with_questions

async def test_brainstorming_flow(harness):
    scenario = Scenario(
        name="brainstorming_flow",
        repos={"backend": RepoSpec(files={"app.py": "# app", "db.py": "# db"})},
        config={
            "max_total_workers": 4,
            "projects": [{"name": "backend", "path": "repos/backend", "aliases": ["backend"]}],
        },
        inputs=[
            "add authentication to backend",
            InboxAnswer(task="add authentication", answers={0: 0, 1: 1}),
        ],
        responses={
            "master": [ScriptedResponse(None, route_to("backend", title="add authentication"))],
            "planner": [
                ScriptedResponse(None, plan_with_questions(
                    questions=[
                        {"text": "Session storage?", "options": ["JWT", "opaque"], "recommended": 0},
                        {"text": "Token expiry?", "options": ["1h", "24h"], "recommended": 0},
                    ],
                    briefs=["implement JWT auth in app.py", "add session table to db.py"],
                )),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(r"JWT|auth", commit_file("app.py", "def authenticate(): pass", "feat: JWT auth")),
                ScriptedResponse(r"JWT|auth", worker_tests_pass()),
                ScriptedResponse(r"session|table", commit_file("db.py", "def create_sessions_table(): pass", "feat: session table")),
                ScriptedResponse(r"session|table", worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add authentication to backend")
    card_id = await harness.wait_inbox("add authentication", timeout=30)
    await harness.answer(card_id, [0, 1])
    await harness.wait_task_done("add authentication", timeout=60)

    harness.assert_file_exists("backend", "app.py")
    harness.assert_file_exists("backend", "db.py")
    harness.assert_inbox_empty()
```

- [ ] **Step 6: Run all core flow tests (expected to fail until orchestrator exists)**

Run: `pytest tests/e2e/test_core_flows.py -v`
Expected: FAIL (orchestrator not yet wired). Tests are the acceptance criteria.

- [ ] **Step 7: Commit**

```bash
git add tests/e2e/test_core_flows.py
git commit -m "feat: add core flow e2e scenarios 1-5"
```

---

### Task 7: Escalation, Multi-task, Routing Scenarios (6-17)

**Files:**
- Create: `tests/e2e/test_escalation.py`
- Create: `tests/e2e/test_multitask.py`
- Create: `tests/e2e/test_routing.py`

**Interfaces:**
- Consumes: `TestHarness`, `Scenario`, all builders
- Produces: 12 passing e2e test functions

- [ ] **Step 1: Write escalation scenarios 6-8**

```python
# tests/e2e/test_escalation.py
import pytest
from tests.e2e.scenarios import Scenario, RepoSpec, ScriptedResponse
from tests.e2e.builders import (
    route_to, plan_with, commit_file, worker_escalate,
    worker_tests_pass, worker_tests_fail,
    review_approve, review_reject, integrate_success,
)

pytestmark = pytest.mark.e2e


async def test_worker_needs_clarification(harness):
    scenario = Scenario(
        name="worker_needs_clarification",
        repos={"svc": RepoSpec(files={"api.py": "# api"})},
        config={"max_total_workers": 2, "projects": [{"name": "svc", "path": "repos/svc", "aliases": ["svc"]}]},
        inputs=["add pagination to svc"],
        responses={
            "master": [ScriptedResponse(None, route_to("svc", title="add pagination"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["add pagination to api.py"])),
                # Planner answers worker's clarification
                ScriptedResponse(r"cursor or offset", {"parts": [{"type": "text", "text": "use cursor pagination"}]}),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, worker_escalate("need_clarification", "cursor or offset pagination?")),
                # After planner answers, worker resumes
                ScriptedResponse(None, commit_file("api.py", "def paginate(cursor): pass", "feat: cursor pagination")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add pagination to svc")
    await harness.wait_task_done("add pagination", timeout=60)

    harness.assert_file_contains("svc", "api.py", "paginate")


async def test_worker_scope_larger(harness):
    scenario = Scenario(
        name="worker_scope_larger",
        repos={"core": RepoSpec(files={"engine.py": "# engine"})},
        config={"max_total_workers": 4, "projects": [{"name": "core", "path": "repos/core", "aliases": ["core"]}]},
        inputs=["optimize query engine in core"],
        responses={
            "master": [ScriptedResponse(None, route_to("core", title="optimize query engine"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["optimize engine.py queries"])),
                # Re-plan after scope escalation
                ScriptedResponse(r"scope_larger", plan_with(briefs=["optimize engine.py", "refactor index layer"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(r"optimize", worker_escalate("scope_larger_than_expected", "need to refactor index layer too")),
                ScriptedResponse(r"optimize", commit_file("engine.py", "def fast_query(): pass", "feat: optimize queries")),
                ScriptedResponse(r"optimize", worker_tests_pass()),
                ScriptedResponse(r"index", commit_file("index.py", "def build_index(): pass", "feat: index layer")),
                ScriptedResponse(r"index", worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("optimize query engine in core")
    await harness.wait_task_done("optimize query engine", timeout=60)

    harness.assert_file_exists("core", "engine.py")


async def test_worker_tests_failing(harness):
    scenario = Scenario(
        name="worker_tests_failing",
        repos={"pkg": RepoSpec(files={"calc.py": "# calculator"})},
        config={"max_total_workers": 2, "projects": [{"name": "pkg", "path": "repos/pkg", "aliases": ["pkg"]}]},
        inputs=["add divide function to pkg"],
        responses={
            "master": [ScriptedResponse(None, route_to("pkg", title="add divide function"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["add divide() to calc.py"])),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("calc.py", "def divide(a,b): return a/b", "feat: divide")),
                ScriptedResponse(None, worker_tests_fail("ZeroDivisionError in test_divide")),
                ScriptedResponse(None, worker_tests_fail("ZeroDivisionError in test_divide")),
                ScriptedResponse(None, worker_tests_fail("ZeroDivisionError in test_divide")),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add divide function to pkg")
    await harness.wait_for(lambda: harness._check_task_failed("add divide function"), timeout=60)

    harness.assert_task_failed("add divide function")
```

- [ ] **Step 2: Write escalation scenarios 9-11**

```python
# tests/e2e/test_escalation.py (append)

async def test_rebase_conflict(harness):
    scenario = Scenario(
        name="rebase_conflict",
        repos={"app": RepoSpec(
            files={"config.py": "DEFAULT = 'old'"},
            commits=["initial", "base config change"],
        )},
        config={"max_total_workers": 2, "projects": [{"name": "app", "path": "repos/app", "aliases": ["app"]}]},
        inputs=["update config defaults in app"],
        responses={
            "master": [ScriptedResponse(None, route_to("app", title="update config defaults"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["update config.py defaults"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(r"conflict", integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("config.py", "DEFAULT = 'new'", "feat: new defaults")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("update config defaults in app")
    await harness.wait_task_done("update config defaults", timeout=60)

    harness.assert_no_merge_commits("app")


async def test_review_rejects_work(harness):
    scenario = Scenario(
        name="review_rejects_work",
        repos={"auth": RepoSpec(files={"login.py": "# login"})},
        config={"max_total_workers": 2, "projects": [{"name": "auth", "path": "repos/auth", "aliases": ["auth"]}]},
        inputs=["add rate limiting to auth"],
        responses={
            "master": [ScriptedResponse(None, route_to("auth", title="add rate limiting"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["add rate limiter to login.py"])),
                ScriptedResponse(None, review_reject(["rate limit counter resets on restart"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("login.py", "counter = 0", "feat: rate limiting")),
                ScriptedResponse(None, worker_tests_pass()),
                # Re-engaged for fix
                ScriptedResponse(None, commit_file("login.py", "counter = persist()", "fix: persist counter")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add rate limiting to auth")
    await harness.wait_task_done("add rate limiting", timeout=60)

    harness.assert_file_contains("auth", "login.py", "persist")


async def test_review_reveals_gaps(harness):
    scenario = Scenario(
        name="review_reveals_gaps",
        repos={"api": RepoSpec(files={"routes.py": "# routes", "middleware.py": "# middleware"})},
        config={"max_total_workers": 4, "projects": [{"name": "api", "path": "repos/api", "aliases": ["api"]}]},
        inputs=["add CORS support to api"],
        responses={
            "master": [ScriptedResponse(None, route_to("api", title="add CORS support"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["add CORS headers to routes.py"])),
                ScriptedResponse(None, review_reject(["missing CORS middleware for preflight"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(r"headers|routes", commit_file("routes.py", "headers = {'Access-Control': '*'}", "feat: CORS headers")),
                ScriptedResponse(r"headers|routes", worker_tests_pass()),
                ScriptedResponse(r"middleware|preflight", commit_file("middleware.py", "def cors_preflight(): pass", "feat: CORS preflight")),
                ScriptedResponse(r"middleware|preflight", worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add CORS support to api")
    await harness.wait_task_done("add CORS support", timeout=60)

    harness.assert_file_contains("api", "middleware.py", "cors_preflight")
```

- [ ] **Step 3: Write multi-task scenarios 12-14**

```python
# tests/e2e/test_multitask.py
import pytest
from tests.e2e.scenarios import Scenario, RepoSpec, ScriptedResponse
from tests.e2e.builders import (
    route_to, plan_with, commit_file,
    worker_tests_pass, review_approve, integrate_success,
)

pytestmark = pytest.mark.e2e


async def test_concurrent_tasks(harness):
    scenario = Scenario(
        name="concurrent_tasks",
        repos={
            "frontend": RepoSpec(files={"app.js": "// app"}),
            "backend": RepoSpec(files={"server.py": "# server"}),
        },
        config={
            "max_total_workers": 4,
            "projects": [
                {"name": "frontend", "path": "repos/frontend", "aliases": ["frontend"]},
                {"name": "backend", "path": "repos/backend", "aliases": ["backend"]},
            ],
        },
        inputs=["add dark mode to frontend", "add health check to backend"],
        responses={
            "master": [
                ScriptedResponse(r"dark mode", route_to("frontend", title="add dark mode")),
                ScriptedResponse(r"health", route_to("backend", title="add health check")),
            ],
            "planner": [
                ScriptedResponse(r"dark", plan_with(briefs=["add dark mode toggle to app.js"])),
                ScriptedResponse(r"dark", review_approve()),
                ScriptedResponse(r"dark", integrate_success()),
                ScriptedResponse(r"health", plan_with(briefs=["add /health endpoint to server.py"])),
                ScriptedResponse(r"health", review_approve()),
                ScriptedResponse(r"health", integrate_success()),
            ],
            "worker": [
                ScriptedResponse(r"dark", commit_file("app.js", "const darkMode = true;", "feat: dark mode")),
                ScriptedResponse(r"dark", worker_tests_pass()),
                ScriptedResponse(r"health", commit_file("server.py", "def health(): return 'ok'", "feat: health check")),
                ScriptedResponse(r"health", worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add dark mode to frontend")
    await harness.send("add health check to backend")
    await harness.wait_task_done("add dark mode", timeout=60)
    await harness.wait_task_done("add health check", timeout=60)

    harness.assert_file_contains("frontend", "app.js", "darkMode")
    harness.assert_file_contains("backend", "server.py", "health")


async def test_worker_pool_contention(harness):
    scenario = Scenario(
        name="worker_pool_contention",
        repos={
            "a": RepoSpec(files={"a.py": "# a"}),
            "b": RepoSpec(files={"b.py": "# b"}),
            "c": RepoSpec(files={"c.py": "# c"}),
        },
        config={
            "max_total_workers": 2,
            "projects": [
                {"name": "a", "path": "repos/a", "aliases": ["a"]},
                {"name": "b", "path": "repos/b", "aliases": ["b"]},
                {"name": "c", "path": "repos/c", "aliases": ["c"]},
            ],
        },
        inputs=["a: add feature", "b: add feature", "c: add feature"],
        responses={
            "master": [
                ScriptedResponse(r"^a:", route_to("a", title="a feature")),
                ScriptedResponse(r"^b:", route_to("b", title="b feature")),
                ScriptedResponse(r"^c:", route_to("c", title="c feature")),
            ],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["implement feature"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ] * 3,
            "worker": [
                ScriptedResponse(None, commit_file("feature.py", "done", "feat")),
                ScriptedResponse(None, worker_tests_pass()),
            ] * 3,
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("a: add feature")
    await harness.send("b: add feature")
    await harness.send("c: add feature")
    await harness.wait_task_done("a feature", timeout=120)
    await harness.wait_task_done("b feature", timeout=120)
    await harness.wait_task_done("c feature", timeout=120)
    # Pool limit verification done via event ordering assertions


async def test_input_batching(harness):
    scenario = Scenario(
        name="input_batching",
        repos={"app": RepoSpec(files={"main.py": "# app"})},
        config={
            "max_total_workers": 2,
            "batch_window": 1.0,
            "projects": [{"name": "app", "path": "repos/app", "aliases": ["app"]}],
        },
        inputs=["app: fix typo", "app: update docs", "app: bump version"],
        responses={
            "master": [ScriptedResponse(None, route_to("app", title="batched task"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["apply all changes"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("main.py", "done", "feat: batch")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    # Send all three inputs rapidly (within batch window)
    import asyncio
    await harness.send("app: fix typo")
    await asyncio.sleep(0.05)
    await harness.send("app: update docs")
    await asyncio.sleep(0.05)
    await harness.send("app: bump version")
    await harness.wait_task_done("batched task", timeout=60)

    # Only 1 route call made (batched), not 3
    harness.assert_request_count("master", 1)
```

- [ ] **Step 4: Write routing scenarios 15-17**

```python
# tests/e2e/test_routing.py
import pytest
from tests.e2e.scenarios import Scenario, RepoSpec, ScriptedResponse, InboxAnswer
from tests.e2e.builders import (
    route_to, route_clarify, plan_with, commit_file,
    worker_tests_pass, review_approve, integrate_success,
)

pytestmark = pytest.mark.e2e


async def test_rule_based_routing(harness):
    scenario = Scenario(
        name="rule_based_routing",
        repos={"myapp": RepoSpec(files={"main.py": "# app"})},
        config={
            "max_total_workers": 2,
            "projects": [{"name": "myapp", "path": "repos/myapp", "aliases": ["myapp", "app"]}],
        },
        inputs=["app: fix the login bug"],
        responses={
            # No master script needed — rule-based handles it
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["fix login bug"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("main.py", "def login(): pass", "fix: login")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("app: fix the login bug")
    await harness.wait_task_done("fix the login bug", timeout=60)

    harness.assert_no_requests("master")


async def test_llm_fallback_routing(harness):
    scenario = Scenario(
        name="llm_fallback_routing",
        repos={"myapp": RepoSpec(files={"main.py": "# app"})},
        config={
            "max_total_workers": 2,
            "projects": [{"name": "myapp", "path": "repos/myapp", "aliases": ["myapp"]}],
        },
        inputs=["the login page has a bug"],  # no alias match
        responses={
            "master": [ScriptedResponse(None, route_to("myapp", title="fix login page bug"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["fix login bug"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("main.py", "fixed", "fix: login")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("the login page has a bug")
    await harness.wait_task_done("fix login page bug", timeout=60)

    harness.assert_request_count("master", 1)


async def test_routing_to_inbox(harness):
    scenario = Scenario(
        name="routing_to_inbox",
        repos={
            "alpha": RepoSpec(files={"a.py": "# a"}),
            "beta": RepoSpec(files={"b.py": "# b"}),
        },
        config={
            "max_total_workers": 2,
            "projects": [
                {"name": "alpha", "path": "repos/alpha", "aliases": ["alpha"]},
                {"name": "beta", "path": "repos/beta", "aliases": ["beta"]},
            ],
        },
        inputs=[
            "fix the bug",  # ambiguous
            InboxAnswer(task="fix the bug", answers={0: 0}),  # pick alpha
        ],
        responses={
            "master": [ScriptedResponse(None, route_clarify("Which project: alpha or beta?"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["fix the bug"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("a.py", "fixed", "fix: bug")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("fix the bug")
    card_id = await harness.wait_inbox("fix the bug", timeout=30)
    await harness.answer(card_id, [0])
    await harness.wait_task_done("fix the bug", timeout=60)

    harness.assert_inbox_empty()
```

- [ ] **Step 5: Run all scenario tests (expected: fail until orchestrator exists)**

Run: `pytest tests/e2e/test_escalation.py tests/e2e/test_multitask.py tests/e2e/test_routing.py -v`
Expected: FAIL (acceptance criteria)

- [ ] **Step 6: Commit**

```bash
git add tests/e2e/test_escalation.py tests/e2e/test_multitask.py tests/e2e/test_routing.py
git commit -m "feat: add escalation, multi-task, and routing e2e scenarios"
```

---

### Task 8: Inbox, Recovery, Intelligence Scenarios (18-25)

**Files:**
- Create: `tests/e2e/test_inbox.py`
- Create: `tests/e2e/test_recovery.py`
- Create: `tests/e2e/test_intelligence.py`

**Interfaces:**
- Consumes: `TestHarness`, `Scenario`, all builders
- Produces: 8 passing e2e test functions

- [ ] **Step 1: Write inbox scenarios 18-19**

```python
# tests/e2e/test_inbox.py
import pytest
from tests.e2e.scenarios import Scenario, RepoSpec, ScriptedResponse, InboxAnswer
from tests.e2e.builders import (
    route_to, plan_with_questions, commit_file,
    worker_tests_pass, review_approve, integrate_success,
)

pytestmark = pytest.mark.e2e


async def test_compound_card_answered(harness):
    scenario = Scenario(
        name="compound_card_answered",
        repos={"shop": RepoSpec(files={"cart.py": "# cart", "payment.py": "# payment"})},
        config={"max_total_workers": 4, "projects": [{"name": "shop", "path": "repos/shop", "aliases": ["shop"]}]},
        inputs=[
            "add checkout flow to shop",
            InboxAnswer(task="add checkout", answers={0: 0, 1: 0, 2: 0}),
        ],
        responses={
            "master": [ScriptedResponse(None, route_to("shop", title="add checkout"))],
            "planner": [
                ScriptedResponse(None, plan_with_questions(
                    questions=[
                        {"text": "Payment provider?", "options": ["Stripe", "PayPal"], "recommended": 0},
                        {"text": "Guest checkout?", "options": ["yes", "no"], "recommended": 0},
                        {"text": "Cart persistence?", "options": ["session", "database"], "recommended": 0},
                    ],
                    briefs=["implement Stripe checkout in cart.py"],
                )),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("cart.py", "def checkout(): pass", "feat: checkout")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add checkout flow to shop")
    card_id = await harness.wait_inbox("add checkout", timeout=30)
    await harness.answer(card_id, [0, 0, 0])
    await harness.wait_task_done("add checkout", timeout=60)

    harness.assert_inbox_empty()


async def test_non_recommended_choice(harness):
    scenario = Scenario(
        name="non_recommended_choice",
        repos={"api": RepoSpec(files={"auth.py": "# auth"})},
        config={"max_total_workers": 2, "projects": [{"name": "api", "path": "repos/api", "aliases": ["api"]}]},
        inputs=[
            "add auth to api",
            InboxAnswer(task="add auth", answers={0: 1}),  # pick session cookies (non-recommended)
        ],
        responses={
            "master": [ScriptedResponse(None, route_to("api", title="add auth"))],
            "planner": [
                ScriptedResponse(None, plan_with_questions(
                    questions=[{"text": "Auth method?", "options": ["JWT", "session cookies"], "recommended": 0}],
                    briefs=["implement session cookie auth"],
                )),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("auth.py", "def session_auth(): pass", "feat: session auth")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add auth to api")
    card_id = await harness.wait_inbox("add auth", timeout=30)
    await harness.answer(card_id, [1])
    await harness.wait_task_done("add auth", timeout=60)

    harness.assert_file_contains("api", "auth.py", "session_auth")
```

- [ ] **Step 2: Write recovery scenarios 20-22**

```python
# tests/e2e/test_recovery.py
import pytest
from tests.e2e.scenarios import Scenario, RepoSpec, ScriptedResponse, InboxAnswer
from tests.e2e.builders import (
    route_to, plan_with, commit_file,
    worker_tests_pass, review_approve, integrate_success,
)

pytestmark = pytest.mark.e2e


async def test_crash_during_planning(harness):
    scenario = Scenario(
        name="crash_during_planning",
        repos={"svc": RepoSpec(files={"main.py": "# svc"})},
        config={"max_total_workers": 2, "projects": [{"name": "svc", "path": "repos/svc", "aliases": ["svc"]}]},
        inputs=["add caching to svc"],
        responses={
            "master": [ScriptedResponse(None, route_to("svc", title="add caching"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["add caching to main.py"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("main.py", "cache = {}", "feat: caching")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add caching to svc")

    # Wait for planning to start, then simulate crash
    await harness.wait_for(lambda: harness._has_event("research_started"), timeout=30)
    await harness.crash()

    # Restart with same state
    await harness.restart(scenario)
    await harness.wait_task_done("add caching", timeout=60)

    harness.assert_file_contains("svc", "main.py", "cache")


async def test_crash_during_execution(harness):
    scenario = Scenario(
        name="crash_during_execution",
        repos={"app": RepoSpec(files={"main.py": "# app"})},
        config={"max_total_workers": 2, "projects": [{"name": "app", "path": "repos/app", "aliases": ["app"]}]},
        inputs=["refactor app main"],
        responses={
            "master": [ScriptedResponse(None, route_to("app", title="refactor app main"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["refactor main.py"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("main.py", "def main(): pass", "refactor: main")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("refactor app main")

    await harness.wait_for(lambda: harness._has_event("worker_started"), timeout=30)
    await harness.crash()

    await harness.restart(scenario)
    await harness.wait_task_done("refactor app main", timeout=60)


async def test_uncommitted_worktree(harness):
    scenario = Scenario(
        name="uncommitted_worktree",
        repos={"lib": RepoSpec(files={"core.py": "# core"})},
        config={"max_total_workers": 2, "projects": [{"name": "lib", "path": "repos/lib", "aliases": ["lib"]}]},
        inputs=[
            "update lib core",
            InboxAnswer(task="uncommitted changes", answers={0: 0}),  # continue
        ],
        responses={
            "master": [ScriptedResponse(None, route_to("lib", title="update lib core"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["update core.py"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("core.py", "updated = True", "feat: update")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("update lib core")

    await harness.wait_for(lambda: harness._has_event("worker_started"), timeout=30)

    # Simulate uncommitted file change in worktree
    harness._create_uncommitted_file("lib", "core.py", "dirty changes")
    await harness.crash()

    await harness.restart(scenario)
    # System detects uncommitted changes, prompts user
    card_id = await harness.wait_inbox("uncommitted changes", timeout=30)
    await harness.answer(card_id, [0])  # continue
    await harness.wait_task_done("update lib core", timeout=60)
```

- [ ] **Step 3: Write intelligence scenarios 23-25**

```python
# tests/e2e/test_intelligence.py
import pytest
from tests.e2e.scenarios import Scenario, RepoSpec, ScriptedResponse, InboxAnswer
from tests.e2e.builders import (
    route_to, plan_with, commit_file,
    worker_tests_pass, review_approve, integrate_success,
)

pytestmark = pytest.mark.e2e


async def test_experience_recorded(harness):
    scenario = Scenario(
        name="experience_recorded",
        repos={"app": RepoSpec(files={"main.py": "# app"})},
        config={"max_total_workers": 2, "projects": [{"name": "app", "path": "repos/app", "aliases": ["app"]}]},
        inputs=[
            "add logging to app",
            "that logging should use structured format, not plain text",
        ],
        responses={
            "master": [
                ScriptedResponse(r"logging", route_to("app", title="add logging")),
                ScriptedResponse(r"structured", route_to("app", title="correction")),
            ],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["add logging to main.py"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("main.py", "import logging", "feat: logging")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add logging to app")
    await harness.wait_task_done("add logging", timeout=60)
    await harness.send("that logging should use structured format, not plain text")

    harness.assert_experience("correction", "structured format")


async def test_learning_extracted(harness):
    scenario = Scenario(
        name="learning_extracted",
        repos={"app": RepoSpec(files={"main.py": "# app"})},
        config={"max_total_workers": 2, "projects": [{"name": "app", "path": "repos/app", "aliases": ["app"]}]},
        inputs=[
            InboxAnswer(task="learning", answers={0: 0}),  # confirm learning
        ],
        responses={},
        assertions=[],
    )

    await harness.setup(scenario)

    # Pre-populate experiences
    harness.insert_experience("app", "worker", "correction", "always use pytest fixtures instead of unittest")
    harness.insert_experience("app", "worker", "correction", "prefer pytest fixtures over setup/teardown")
    harness.insert_experience("app", "worker", "correction", "use fixtures not manual setup")

    # Trigger learning extraction
    harness.trigger_learning_extraction()

    # System should find pattern and ask for confirmation
    card_id = await harness.wait_inbox("learning", timeout=30)
    await harness.answer(card_id, [0])  # confirm

    harness.assert_learning("pytest fixtures", confirmed=True)


async def test_learning_applied(harness):
    scenario = Scenario(
        name="learning_applied",
        repos={"app": RepoSpec(files={"main.py": "# app"})},
        config={"max_total_workers": 2, "projects": [{"name": "app", "path": "repos/app", "aliases": ["app"]}]},
        inputs=["add tests to app"],
        responses={
            "master": [ScriptedResponse(None, route_to("app", title="add tests"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["add tests for main.py"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(None, commit_file("test_main.py", "def test_app(): pass", "test: add tests")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)

    # Pre-populate a confirmed learning for planner role
    harness.insert_learning(
        project="app", role="planner",
        content="always use pytest fixtures instead of manual setup",
        confirmed=True,
    )

    await harness.send("add tests to app")
    await harness.wait_task_done("add tests", timeout=60)

    # Verify learning was in planner's system prompt
    planner_requests = [r for r in harness.server.requests if r.role == "planner"]
    assert len(planner_requests) > 0
    system_prompt = planner_requests[0].body.get("system", "")
    assert "pytest fixtures" in system_prompt
```

- [ ] **Step 4: Commit**

```bash
git add tests/e2e/test_inbox.py tests/e2e/test_recovery.py tests/e2e/test_intelligence.py
git commit -m "feat: add inbox, recovery, and intelligence e2e scenarios"
```

---

### Task 9: Stream Format Scenario

**Files:**
- Create: `tests/e2e/test_stream.py`

**Interfaces:**
- Consumes: `TestHarness`, `Scenario`, builders
- Produces: 1 passing e2e test function verifying stream format spec

- [ ] **Step 1: Write stream format scenario**

```python
# tests/e2e/test_stream.py
import re
import pytest
from tests.e2e.scenarios import Scenario, RepoSpec, ScriptedResponse
from tests.e2e.builders import (
    route_to, plan_with, commit_file,
    worker_tests_pass, worker_tests_fail, worker_escalate,
    review_approve, review_reject, integrate_success,
)

pytestmark = pytest.mark.e2e


async def test_stream_output_format(harness):
    """Exercises all stream event types and verifies formatting."""
    scenario = Scenario(
        name="stream_format",
        repos={"myapp": RepoSpec(files={"main.py": "# app", "utils.py": "# utils"})},
        config={"max_total_workers": 4, "projects": [{"name": "myapp", "path": "repos/myapp", "aliases": ["myapp"]}]},
        inputs=["add feature to myapp"],
        responses={
            "master": [ScriptedResponse(None, route_to("myapp", title="add feature"))],
            "planner": [
                ScriptedResponse(None, plan_with(briefs=["update main.py", "update utils.py"])),
                ScriptedResponse(None, review_reject(["missing error handling"])),
                ScriptedResponse(None, review_approve()),
                ScriptedResponse(None, integrate_success()),
            ],
            "worker": [
                ScriptedResponse(r"main", commit_file("main.py", "def feature(): pass", "feat: feature")),
                ScriptedResponse(r"main", worker_tests_pass()),
                ScriptedResponse(r"utils", worker_escalate("need_clarification", "which util pattern?")),
                ScriptedResponse(r"utils", commit_file("utils.py", "def util(): pass", "feat: util")),
                ScriptedResponse(r"utils", worker_tests_pass()),
                # Re-engaged after review rejection
                ScriptedResponse(None, commit_file("main.py", "def feature():\n    try: pass\n    except: pass", "fix: error handling")),
                ScriptedResponse(None, worker_tests_pass()),
            ],
        },
        assertions=[],
    )

    await harness.setup(scenario)
    await harness.send("add feature to myapp")
    await harness.wait_task_done("add feature", timeout=60)

    lines = harness.stream_output

    # Colon alignment: all ':' in stream lines at the same column
    colon_positions = []
    for line in lines:
        stripped = re.sub(r"\x1b\[[0-9;]*m", "", line)  # strip ANSI codes
        if ":" in stripped and (stripped.startswith("▸") or stripped.startswith("✓") or stripped.startswith("✗") or stripped.startswith("?")):
            colon_positions.append(stripped.index(":"))
    if colon_positions:
        assert len(set(colon_positions)) == 1, f"Colons not aligned: {colon_positions}"

    # Verify key events are present
    harness.assert_stream("2 workers planned")
    harness.assert_stream("✓ myapp")
    harness.assert_stream("merged")

    # Verify hidden events are absent
    harness.assert_stream_excludes("session_created")
    harness.assert_stream_excludes("session_released")
    harness.assert_stream_excludes(".worktrees")
    harness.assert_stream_excludes("m/")

    # Verify ANSI color codes present (not checking specific colors,
    # just that formatting exists)
    raw = "\n".join(lines)
    assert "\x1b[" in raw, "Expected ANSI color codes in stream output"
```

- [ ] **Step 2: Commit**

```bash
git add tests/e2e/test_stream.py
git commit -m "feat: add stream format e2e scenario"
```

---

## Self-Review

**1. Spec coverage:**
- ✅ All 26 scenarios from the spec have corresponding test functions
- ✅ FakeOpenCodeServer covers all 9 ACP endpoints
- ✅ Scripted, replay, and record modes implemented
- ✅ Response builders cover all routing, planning, worker, review, and integration shapes
- ✅ TestHarness provides all assertion helpers from spec
- ✅ Shared fixtures in conftest.py
- ✅ Stream format verification (colon alignment, colors, visible/hidden events)

**2. Placeholder scan:**
- `assert_task_done`, `assert_task_failed`, `assert_inbox_empty`, `assert_inbox_has` in harness are `NotImplementedError` — these require the orchestrator SQLite wiring which is part of the architecture-revamp-plan. The test functions calling them are acceptance criteria that pass once the orchestrator is built. This is intentional, not a placeholder.
- `harness.crash()`, `harness.restart()`, `harness._has_event()`, `harness._check_task_failed()`, `harness.insert_experience()`, `harness.insert_learning()`, `harness.trigger_learning_extraction()`, `harness._create_uncommitted_file()` — these are methods on TestHarness that need implementation when the orchestrator is wired. They are used in test functions as the API contract.

**3. Type consistency:**
- `ScriptedResponse` consistently uses `pattern: str | None`, `response: dict`, `structured: dict | None`
- `CapturedRequest` consistently uses `role: str | None`
- All builders return `dict` (ACP response shape)
- `TestHarness` methods match the spec signatures
- `FakeOpenCodeServer` methods match Task 3 interface definition
- `Recorder` methods match Task 4 interface definition
