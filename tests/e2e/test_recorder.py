from __future__ import annotations

import aiohttp
import pytest
from tests.e2e.recorder import Recorder, RecordedPair
from tests.e2e.server import FakeOpenCodeServer
from tests.e2e.scenarios import ScriptedResponse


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


def test_recorder_load_empty(tmp_path):
    path = tmp_path / "nonexistent.jsonl"
    rec = Recorder(path)
    pairs = rec.load()
    assert pairs == []


def test_hash_prompt_deterministic():
    h1 = Recorder.hash_prompt("hello world")
    h2 = Recorder.hash_prompt("hello world")
    assert h1 == h2
    assert len(h1) == 16


def test_hash_prompt_different_inputs():
    h1 = Recorder.hash_prompt("hello")
    h2 = Recorder.hash_prompt("world")
    assert h1 != h2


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


async def test_replay_falls_back_to_generic(replay_server):
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{replay_server.url}/session",
            json={"title": "test-planner"},
        ) as resp:
            sid = (await resp.json())["id"]
        async with session.post(
            f"{replay_server.url}/session/{sid}/message",
            json={"parts": [{"type": "text", "text": "unmatched prompt"}]},
        ) as resp:
            data = await resp.json()
            assert data["parts"][0]["text"] == "ok"


@pytest.fixture
async def upstream_server():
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
        # Create session on proxy — it auto-creates on upstream too
        async with session.post(
            f"{proxy.url}/session",
            json={"title": "test-planner"},
        ) as resp:
            proxy_sid = (await resp.json())["id"]

        # Send message to proxy — it should forward to upstream
        async with session.post(
            f"{proxy.url}/session/{proxy_sid}/message",
            json={"parts": [{"type": "text", "text": "proxy test"}]},
        ) as resp:
            data = await resp.json()
            assert data["parts"][0]["text"] == "upstream reply"

    await proxy.stop()

    pairs = Recorder(recording).load()
    assert len(pairs) >= 1
    assert pairs[0].role == "planner"
