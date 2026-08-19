from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from master.sessions.acp import ACPBackend
from master.sessions.backend import AgentBackend
from master.sessions.client import OpenCodeClient


@pytest.fixture
def mock_client() -> OpenCodeClient:
    client = MagicMock(spec=OpenCodeClient)
    _counter = iter(range(1, 100))
    client.start_server = AsyncMock(side_effect=lambda **kw: (12345, 8080))
    client.stop_server = AsyncMock()
    client.create_session = AsyncMock(side_effect=lambda *a, **kw: f"ses-{next(_counter):03d}")
    client.send = AsyncMock(return_value="response text")
    client.abort = AsyncMock()
    client.get_output_tokens = AsyncMock(return_value=42)
    return client


def test_acp_backend_is_agent_backend(mock_client: OpenCodeClient) -> None:
    backend = ACPBackend(mock_client)
    assert isinstance(backend, AgentBackend)


@pytest.mark.asyncio
async def test_create_session_starts_server_and_creates_session(
    mock_client: OpenCodeClient,
) -> None:
    backend = ACPBackend(mock_client)
    sid = await backend.create_session(cwd=Path("/work"), permission="allow", model="o/m")

    assert sid == "ses-001"
    mock_client.start_server.assert_awaited_once_with(cwd=Path("/work"), permission="allow")
    mock_client.create_session.assert_awaited_once_with(8080, "master", model="o/m")


@pytest.mark.asyncio
async def test_create_session_stops_server_on_failure(mock_client: OpenCodeClient) -> None:
    mock_client.create_session = AsyncMock(side_effect=RuntimeError("nope"))
    backend = ACPBackend(mock_client)

    with pytest.raises(RuntimeError, match="nope"):
        await backend.create_session()

    mock_client.stop_server.assert_awaited_once_with(12345)


@pytest.mark.asyncio
async def test_send_delegates_to_client(mock_client: OpenCodeClient) -> None:
    backend = ACPBackend(mock_client)
    sid = await backend.create_session()

    result = await backend.send(sid, "do work", system="be helpful")

    assert result == "response text"
    mock_client.send.assert_awaited_once_with(8080, "ses-001", "do work", system="be helpful")


@pytest.mark.asyncio
async def test_abort_delegates_to_client(mock_client: OpenCodeClient) -> None:
    backend = ACPBackend(mock_client)
    sid = await backend.create_session()

    await backend.abort(sid)

    mock_client.abort.assert_awaited_once_with(8080, "ses-001")


@pytest.mark.asyncio
async def test_get_output_tokens_delegates_to_client(mock_client: OpenCodeClient) -> None:
    backend = ACPBackend(mock_client)
    sid = await backend.create_session()

    tokens = await backend.get_output_tokens(sid)

    assert tokens == 42
    mock_client.get_output_tokens.assert_awaited_once_with(8080, "ses-001")


@pytest.mark.asyncio
async def test_close_session_stops_server(mock_client: OpenCodeClient) -> None:
    backend = ACPBackend(mock_client)
    sid = await backend.create_session()

    await backend.close_session(sid)

    mock_client.stop_server.assert_awaited_once_with(12345)


@pytest.mark.asyncio
async def test_shutdown_stops_all_servers(mock_client: OpenCodeClient) -> None:
    backend = ACPBackend(mock_client)
    await backend.create_session()
    await backend.create_session()

    await backend.shutdown()

    assert mock_client.stop_server.await_count == 2


@pytest.mark.asyncio
async def test_close_unknown_session_is_noop(mock_client: OpenCodeClient) -> None:
    backend = ACPBackend(mock_client)
    await backend.close_session("nonexistent")
    mock_client.stop_server.assert_not_awaited()
