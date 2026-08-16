from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from master.config import VoiceConfig
from master.ui.voice_adapter import VoiceAdapter


@pytest.fixture
def config() -> VoiceConfig:
    return VoiceConfig(enabled=True)


@pytest.fixture
def adapter(config: VoiceConfig) -> VoiceAdapter:
    return VoiceAdapter(config, on_text=AsyncMock())


def test_adapter_initializes(adapter: VoiceAdapter) -> None:
    assert not adapter.is_listening


@pytest.mark.asyncio
async def test_adapter_start_sets_listening(adapter: VoiceAdapter) -> None:
    with patch("master.ui.voice_adapter.VoiceAdapter._capture_loop", new_callable=AsyncMock):
        await adapter.start()
        assert adapter.is_listening


@pytest.mark.asyncio
async def test_adapter_stop_clears_listening(adapter: VoiceAdapter) -> None:
    with patch("master.ui.voice_adapter.VoiceAdapter._capture_loop", new_callable=AsyncMock):
        await adapter.start()
        await adapter.stop()
        assert not adapter.is_listening


@pytest.mark.asyncio
async def test_disabled_config_is_noop() -> None:
    adapter = VoiceAdapter(VoiceConfig(enabled=False), on_text=AsyncMock())
    await adapter.start()
    assert not adapter.is_listening
