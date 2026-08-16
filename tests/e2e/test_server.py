import aiohttp
import pytest
from tests.e2e.server import FakeOpenCodeServer
from tests.e2e.scenarios import ScriptedResponse
from tests.e2e.builders import route_to


@pytest.fixture
async def server():
    s = FakeOpenCodeServer()
    await s.start()
    yield s
    await s.stop()


@pytest.mark.asyncio
async def test_server_starts_and_serves_health(server):
    async with aiohttp.ClientSession() as session:
        async with session.get(f"{server.url}/global/health") as resp:
            assert resp.status == 200
            data = await resp.json()
            assert data["healthy"] is True


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_scripted_response_returned(server):
    resp_payload = route_to("myapp")
    server.add_script("planner", ScriptedResponse(
        pattern="add.*function",
        response=resp_payload,
    ))
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "test-planner"}) as resp:
            sid = (await resp.json())["id"]
        async with session.post(f"{server.url}/session/{sid}/message", json={
            "parts": [{"type": "text", "text": "add a greet function"}],
        }) as resp:
            data = await resp.json()
            assert data["info"]["structured"]["project"] == "myapp"


@pytest.mark.asyncio
async def test_unmatched_returns_generic(server):
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "test-planner"}) as resp:
            sid = (await resp.json())["id"]
        async with session.post(f"{server.url}/session/{sid}/message", json={
            "parts": [{"type": "text", "text": "no matching script"}],
        }) as resp:
            data = await resp.json()
            assert data["parts"][0]["text"] == "ok"


@pytest.mark.asyncio
async def test_scripted_response_consumed_once(server):
    server.add_script("planner", ScriptedResponse(pattern=None, response=route_to("app1")))
    server.add_script("planner", ScriptedResponse(pattern=None, response=route_to("app2")))
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "test-planner"}) as resp:
            sid = (await resp.json())["id"]
        async with session.post(f"{server.url}/session/{sid}/message", json={
            "parts": [{"type": "text", "text": "anything"}],
        }) as resp:
            data = await resp.json()
            assert data["info"]["structured"]["project"] == "app1"
        async with session.post(f"{server.url}/session/{sid}/message", json={
            "parts": [{"type": "text", "text": "anything"}],
        }) as resp:
            data = await resp.json()
            assert data["info"]["structured"]["project"] == "app2"


@pytest.mark.asyncio
async def test_requests_captured(server):
    async with aiohttp.ClientSession() as session:
        await session.post(f"{server.url}/session", json={"title": "test-planner"})
    assert len(server.requests) == 1
    assert server.requests[0].method == "POST"
    assert server.requests[0].path == "/session"


@pytest.mark.asyncio
async def test_delete_session(server):
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "test-worker"}) as resp:
            sid = (await resp.json())["id"]
        assert sid in server.sessions
        await session.delete(f"{server.url}/session/{sid}")
        assert sid not in server.sessions


@pytest.mark.asyncio
async def test_session_status(server):
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "test-planner"}) as resp:
            sid = (await resp.json())["id"]
        async with session.get(f"{server.url}/session/status") as resp:
            data = await resp.json()
            assert sid in data
            assert data[sid]["type"] == "idle"


@pytest.mark.asyncio
async def test_abort_session(server):
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "test-worker"}) as resp:
            sid = (await resp.json())["id"]
        async with session.post(f"{server.url}/session/{sid}/abort") as resp:
            assert resp.status == 200
    abort_reqs = [r for r in server.requests if "abort" in r.path]
    assert len(abort_reqs) == 1


@pytest.mark.asyncio
async def test_prompt_async(server):
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "test-planner"}) as resp:
            sid = (await resp.json())["id"]
        async with session.post(f"{server.url}/session/{sid}/prompt_async", json={
            "parts": [{"type": "text", "text": "do something"}],
        }) as resp:
            assert resp.status == 202


@pytest.mark.asyncio
async def test_role_inference(server):
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{server.url}/session", json={"title": "task-planner-1"}) as resp:
            sid1 = (await resp.json())["id"]
        async with session.post(f"{server.url}/session", json={"title": "worker-abc"}) as resp:
            sid2 = (await resp.json())["id"]
        async with session.post(f"{server.url}/session", json={"title": "master-router"}) as resp:
            sid3 = (await resp.json())["id"]
    assert server.sessions[sid1]["role"] == "planner"
    assert server.sessions[sid2]["role"] == "worker"
    assert server.sessions[sid3]["role"] == "master"
