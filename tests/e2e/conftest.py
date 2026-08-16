from __future__ import annotations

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
    s = FakeOpenCodeServer(mode="scripted")
    await s.start()
    yield s
    await s.stop()


@pytest.fixture
def simple_repo():
    return RepoSpec(files={"main.py": "# empty"})
