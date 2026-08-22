"""Tests for TransportRecorder."""
from __future__ import annotations
import json
from pathlib import Path
from unittest.mock import AsyncMock
import pytest
from tests.integration.recorder import TransportRecorder


@pytest.mark.asyncio
async def test_record_and_replay(tmp_path):
    """Record a call, then replay it."""
    rec_path = tmp_path / "recordings"
    rec_path.mkdir()

    # Record mode
    recorder = TransportRecorder("record", rec_path, "test_basic")
    real_call = AsyncMock(return_value="Paris is the capital of France.")
    result = await recorder.intercept("What is the capital of France?", real_call)
    assert result == "Paris is the capital of France."
    real_call.assert_awaited_once()
    recorder.save()

    # Replay mode
    replayer = TransportRecorder("replay", rec_path, "test_basic")
    replayer.load()
    replay_call = AsyncMock(return_value="should not be called")
    result = await replayer.intercept("What is the capital of France?", replay_call)
    assert result == "Paris is the capital of France."
    replay_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_mode_passes_through(tmp_path):
    """Live mode calls through without recording."""
    recorder = TransportRecorder("live", tmp_path, "test_live")
    real_call = AsyncMock(return_value="hello")
    result = await recorder.intercept("hi", real_call)
    assert result == "hello"
    real_call.assert_awaited_once()


@pytest.mark.asyncio
async def test_replay_missing_raises(tmp_path):
    """Replay with no recording raises."""
    recorder = TransportRecorder("replay", tmp_path, "test_missing")
    with pytest.raises(FileNotFoundError):
        recorder.load()


@pytest.mark.asyncio
async def test_multiple_calls_ordered(tmp_path):
    """Multiple recorded calls replay in order."""
    rec_path = tmp_path / "recordings"
    rec_path.mkdir()

    recorder = TransportRecorder("record", rec_path, "test_multi")
    call1 = AsyncMock(return_value="one")
    call2 = AsyncMock(return_value="two")
    await recorder.intercept("first", call1)
    await recorder.intercept("second", call2)
    recorder.save()

    replayer = TransportRecorder("replay", rec_path, "test_multi")
    replayer.load()
    noop = AsyncMock()
    r1 = await replayer.intercept("first", noop)
    r2 = await replayer.intercept("second", noop)
    assert r1 == "one"
    assert r2 == "two"
