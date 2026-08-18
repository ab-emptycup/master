from __future__ import annotations

import subprocess

import pytest

from tests.e2e.harness import TestHarness
from tests.e2e.scenarios import RepoSpec, Scenario, ScriptedResponse
from master.events.types import EventType
from master.core.entities import Question, Answer


@pytest.fixture
def minimal_scenario():
    return Scenario(
        name="minimal",
        repos={"myapp": RepoSpec(files={"main.py": "print('hello')"})},
        config={},
        inputs=["add a greeting"],
        responses={},
        assertions=[],
    )


@pytest.mark.asyncio
async def test_harness_creates_repo(tmp_path, minimal_scenario):
    h = TestHarness(tmp_path)
    await h.setup(minimal_scenario)
    try:
        repo = h.repo_path("myapp")
        assert repo.exists()
        assert (repo / "main.py").exists()
        assert (repo / ".git").is_dir()
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_harness_initializes_db(tmp_path, minimal_scenario):
    h = TestHarness(tmp_path)
    await h.setup(minimal_scenario)
    try:
        tables = await h.store.fetch_all(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        names = {row["name"] for row in tables}
        assert "events" in names
        assert "tasks" in names
        assert "inbox" in names
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_harness_starts_fake_server(tmp_path, minimal_scenario):
    h = TestHarness(tmp_path)
    await h.setup(minimal_scenario)
    try:
        assert h.server.url.startswith("http://")
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_harness_send_emits_event(tmp_path, minimal_scenario):
    h = TestHarness(tmp_path)
    await h.setup(minimal_scenario)
    try:
        await h.send("test input")
        await h.assert_event(EventType.INPUT_RECEIVED, text="test input")
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_harness_pool_acquires_session(tmp_path, minimal_scenario):
    h = TestHarness(tmp_path)
    await h.setup(minimal_scenario)
    try:
        from master.core.enums import Role
        session = await h.pool.acquire(Role.MASTER)
        assert session.id is not None
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_harness_pool_sends_to_fake_server(tmp_path, minimal_scenario):
    h = TestHarness(tmp_path)
    await h.setup(minimal_scenario)
    try:
        from master.core.enums import Role
        session = await h.pool.acquire(Role.MASTER)
        response = await h.pool.send(session.id, "hello")
        assert isinstance(response, str)
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_harness_file_assertions(tmp_path, minimal_scenario):
    h = TestHarness(tmp_path)
    await h.setup(minimal_scenario)
    try:
        h.assert_file_exists("myapp", "main.py")
        h.assert_file_contains("myapp", "main.py", "hello")
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_harness_inbox_integration(tmp_path, minimal_scenario):
    h = TestHarness(tmp_path)
    await h.setup(minimal_scenario)
    try:
        await h.store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) VALUES (?, ?, ?, ?, ?)",
            ("t1", "myapp", "planning", "feature", "test task"),
        )
        q = Question(text="pick one", options=("a", "b"), recommended=0, followups={})
        card_id = await h.inbox.create_card("t1", [q])
        await h.assert_inbox_has("myapp", 1)
        await h.answer(card_id, [Answer(question_index=0, selected_option=0)])
        await h.assert_inbox_empty()
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_harness_stream_capture(tmp_path):
    scenario = Scenario(
        name="stream_test",
        repos={"myapp": RepoSpec(files={"a.py": ""})},
        config={},
        inputs=[],
        responses={},
        assertions=[],
    )
    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        await h.store.execute(
            "INSERT INTO tasks (id, project, status, kind, summary) "
            "VALUES ('t1', 'myapp', 'done', 'feature', 'add greeting')",
        )
        await h.bus.emit(
            EventType.TASK_COMPLETED, project="myapp", task_id="t1",
            data={"summary": "done"},
        )
        h.assert_stream("add greeting")
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_harness_no_merge_commits(tmp_path, minimal_scenario):
    h = TestHarness(tmp_path)
    await h.setup(minimal_scenario)
    try:
        h.assert_no_merge_commits("myapp")
    finally:
        await h.teardown()


@pytest.mark.asyncio
async def test_harness_repo_with_history(tmp_path):
    scenario = Scenario(
        name="history_test",
        repos={"myapp": RepoSpec(
            files={"main.py": "v1"},
            commits=["add feature", "fix bug"],
        )},
        config={},
        inputs=[],
        responses={},
        assertions=[],
    )
    h = TestHarness(tmp_path)
    await h.setup(scenario)
    try:
        result = subprocess.run(
            ["git", "log", "--oneline"], cwd=h.repo_path("myapp"),
            capture_output=True, text=True,
        )
        lines = result.stdout.strip().split("\n")
        assert len(lines) == 3  # initial + 2 commits
    finally:
        await h.teardown()
