"""Tests for Eagle HTTP adapter transport layer."""

from __future__ import annotations

import json
import struct
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from master.eagle import EAGLE_API_VERSION, EAGLE_SCHEMA_VERSION
from master.eagle.config import EagleConfig
from master.eagle.errors import (
    DuplicateMapping,
    IdempotencyConflict,
    InvalidCapture,
    MappingNotFound,
    MappingProjectMissing,
    PageUnregistered,
    TaskNotFeedbackable,
    TaskProjectMismatch,
    UnsupportedURL,
    WrongInstance,
)
from master.eagle.http import EagleHTTPAdapter
from master.eagle.models import PageMapping

_TOKEN = "a" * 64
_INSTANCE_ID = "test-instance-00000000-0000-0000-0000-000000000000"
_EXTENSION_ID = "abcdefghijklmnopqrstuvwxyzabcdef"
_MASTER_VERSION = "0.1.0-test"
_PROJECT_NAMES = ("myproj", "other")


def _make_png(width: int = 1, height: int = 1) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00"
    ihdr_len = struct.pack(">I", len(ihdr_data))
    ihdr = ihdr_len + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    iend = b"\x00\x00\x00\x00IEND\xaeB`\x82"
    return sig + ihdr + iend


def _mock_service() -> MagicMock:
    svc = MagicMock()
    svc.resolve_page = AsyncMock(return_value=None)
    svc.list_mappings = AsyncMock(return_value=[])
    svc.create_mapping = AsyncMock()
    svc.update_mapping = AsyncMock()
    svc.delete_mapping = AsyncMock()
    svc.list_eligible_tasks = AsyncMock(return_value=[])
    svc.submit_capture = AsyncMock()
    svc.get_submission_status = AsyncMock(return_value=None)
    return svc


def _config(**overrides) -> EagleConfig:
    defaults = {
        "enabled": True,
        "port": 0,
        "allowed_extension_ids": (_EXTENSION_ID,),
    }
    defaults.update(overrides)
    return EagleConfig(**defaults)


def _adapter(service=None, config=None) -> EagleHTTPAdapter:
    return EagleHTTPAdapter(
        service=service or _mock_service(),
        config=config or _config(),
        token=_TOKEN,
        instance_id=_INSTANCE_ID,
        master_version=_MASTER_VERSION,
        project_names=_PROJECT_NAMES,
    )


@pytest.fixture
async def client():
    """Create a test client with a mocked service."""
    svc = _mock_service()
    adapter = _adapter(service=svc)
    app = adapter._build_app()
    server = TestServer(app)
    c = TestClient(server)
    await c.start_server()
    adapter._running = True
    c._eagle_service = svc
    c._eagle_adapter = adapter
    yield c
    await c.close()


def _auth_headers(**extra) -> dict:
    h = {"Authorization": f"Bearer {_TOKEN}", "Host": "127.0.0.1:8765"}
    h.update(extra)
    return h


def _mutation_headers(**extra) -> dict:
    h = _auth_headers(**{"X-Master-Instance-ID": _INSTANCE_ID})
    h.update(extra)
    return h


# -- Health --

async def test_health_returns_200_unauthenticated(client):
    resp = await client.get(
        "/eagle/v1/health", headers={"Host": "127.0.0.1:8765"}
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["status"] == "ok"
    assert body["api_version"] == EAGLE_API_VERSION


async def test_health_no_auth_required(client):
    resp = await client.get(
        "/eagle/v1/health", headers={"Host": "127.0.0.1:8765"}
    )
    assert resp.status == 200


# -- Auth --

async def test_missing_token_returns_401(client):
    resp = await client.get(
        "/eagle/v1/handshake?url=https://example.com",
        headers={"Host": "127.0.0.1:8765"},
    )
    assert resp.status == 401
    body = await resp.json()
    assert body["error"]["code"] == "unauthorized"


async def test_wrong_token_returns_401(client):
    resp = await client.get(
        "/eagle/v1/handshake?url=https://example.com",
        headers={"Authorization": "Bearer wrong", "Host": "127.0.0.1:8765"},
    )
    assert resp.status == 401


async def test_correct_token_proceeds(client):
    resp = await client.get(
        "/eagle/v1/handshake?url=https://example.com",
        headers=_auth_headers(),
    )
    assert resp.status == 200


# -- CORS --

async def test_allowed_origin_returns_exact_origin(client):
    origin = f"chrome-extension://{_EXTENSION_ID}"
    resp = await client.get(
        "/eagle/v1/handshake?url=https://example.com",
        headers=_auth_headers(Origin=origin),
    )
    assert resp.status == 200
    assert resp.headers["Access-Control-Allow-Origin"] == origin
    assert "Origin" in resp.headers.get("Vary", "")


async def test_disallowed_origin_returns_403(client):
    resp = await client.get(
        "/eagle/v1/handshake?url=https://example.com",
        headers=_auth_headers(Origin="https://evil.com"),
    )
    assert resp.status == 403
    body = await resp.json()
    assert body["error"]["code"] == "disallowed_origin"


async def test_disallowed_origin_blocks_before_handler(client):
    """Verify disallowed origin is rejected before the handler runs."""
    resp = await client.post(
        "/eagle/v1/page-mappings",
        json={"url": "https://x.com", "project": "p", "path_prefix": "/"},
        headers={
            **_mutation_headers(),
            "Origin": "https://evil.com",
        },
    )
    assert resp.status == 403
    client._eagle_service.create_mapping.assert_not_called()


# -- Preflight --

async def test_preflight_without_auth_succeeds(client):
    origin = f"chrome-extension://{_EXTENSION_ID}"
    resp = await client.options(
        "/eagle/v1/handshake",
        headers={
            "Host": "127.0.0.1:8765",
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.status == 204
    assert resp.headers["Access-Control-Allow-Origin"] == origin
    assert "Authorization" in resp.headers.get(
        "Access-Control-Allow-Headers", ""
    )


async def test_preflight_disallowed_origin_returns_403(client):
    resp = await client.options(
        "/eagle/v1/handshake",
        headers={
            "Host": "127.0.0.1:8765",
            "Origin": "https://evil.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.status == 403


async def test_preflight_disallowed_headers_returns_403(client):
    origin = f"chrome-extension://{_EXTENSION_ID}"
    resp = await client.options(
        "/eagle/v1/handshake",
        headers={
            "Host": "127.0.0.1:8765",
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "Authorization, X-Evil-Header",
        },
    )
    assert resp.status == 403
    body = await resp.json()
    assert body["error"]["code"] == "disallowed_headers"


async def test_preflight_allowed_headers_succeeds(client):
    origin = f"chrome-extension://{_EXTENSION_ID}"
    resp = await client.options(
        "/eagle/v1/handshake",
        headers={
            "Host": "127.0.0.1:8765",
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": (
                "Authorization, Content-Type, X-Master-Instance-ID"
            ),
        },
    )
    assert resp.status == 204


# -- Host validation --

async def test_non_loopback_host_returns_403(client):
    resp = await client.get(
        "/eagle/v1/health",
        headers={"Host": "evil.example.com"},
    )
    assert resp.status == 403
    body = await resp.json()
    assert body["error"]["code"] == "forbidden_host"


async def test_localhost_host_accepted(client):
    resp = await client.get(
        "/eagle/v1/health",
        headers={"Host": "localhost:8765"},
    )
    assert resp.status == 200


# -- Instance validation --

async def test_missing_instance_id_on_post_returns_409(client):
    resp = await client.post(
        "/eagle/v1/page-mappings",
        json={
            "url": "https://example.com",
            "project": "myproj",
            "path_prefix": "/",
        },
        headers=_auth_headers(),
    )
    assert resp.status == 409
    body = await resp.json()
    assert body["error"]["code"] == "wrong_instance"


async def test_wrong_instance_id_returns_409(client):
    resp = await client.post(
        "/eagle/v1/page-mappings",
        json={
            "url": "https://example.com",
            "project": "myproj",
            "path_prefix": "/",
        },
        headers=_auth_headers(**{"X-Master-Instance-ID": "wrong-id"}),
    )
    assert resp.status == 409


# -- Handshake --

async def test_handshake_returns_full_response(client):
    mapping = PageMapping(
        id="map-test", origin="https://example.com", path_prefix="/",
        project="myproj", created_at="2025-01-01T00:00:00Z",
        updated_at="2025-01-01T00:00:00Z",
    )
    client._eagle_service.resolve_page.return_value = mapping

    resp = await client.get(
        "/eagle/v1/handshake?url=https://example.com/app",
        headers=_auth_headers(),
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["schema_version"] == EAGLE_SCHEMA_VERSION
    assert body["api_version"] == EAGLE_API_VERSION
    assert body["master_version"] == _MASTER_VERSION
    assert body["instance_id"] == _INSTANCE_ID
    assert body["capabilities"]["screenshots"] is True
    assert body["page"]["id"] == "map-test"
    assert body["projects"] == list(_PROJECT_NAMES)


async def test_handshake_missing_url_returns_400(client):
    resp = await client.get("/eagle/v1/handshake", headers=_auth_headers())
    assert resp.status == 400


# -- Page mappings CRUD --

async def test_list_mappings(client):
    mapping = PageMapping(
        id="map-1", origin="https://example.com", path_prefix="/app",
        project="myproj", created_at="2025-01-01T00:00:00Z",
        updated_at="2025-01-01T00:00:00Z",
    )
    client._eagle_service.list_mappings.return_value = [mapping]

    resp = await client.get(
        "/eagle/v1/page-mappings?url=https://example.com",
        headers=_auth_headers(),
    )
    assert resp.status == 200
    body = await resp.json()
    assert len(body["mappings"]) == 1
    assert body["mappings"][0]["id"] == "map-1"


async def test_create_mapping(client):
    mapping = PageMapping(
        id="map-new", origin="https://example.com", path_prefix="/",
        project="myproj", created_at="2025-01-01T00:00:00Z",
        updated_at="2025-01-01T00:00:00Z",
    )
    client._eagle_service.create_mapping.return_value = mapping

    resp = await client.post(
        "/eagle/v1/page-mappings",
        json={
            "url": "https://example.com",
            "path_prefix": "/",
            "project": "myproj",
        },
        headers=_mutation_headers(),
    )
    assert resp.status == 201
    body = await resp.json()
    assert body["id"] == "map-new"


async def test_update_mapping(client):
    mapping = PageMapping(
        id="map-updated", origin="https://example.com", path_prefix="/new",
        project="myproj", created_at="2025-01-01T00:00:00Z",
        updated_at="2025-01-01T00:00:00Z",
    )
    client._eagle_service.update_mapping.return_value = mapping

    resp = await client.put(
        "/eagle/v1/page-mappings/map-old",
        json={
            "url": "https://example.com",
            "path_prefix": "/new",
            "project": "myproj",
        },
        headers=_mutation_headers(),
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["id"] == "map-updated"


async def test_delete_mapping(client):
    resp = await client.delete(
        "/eagle/v1/page-mappings/map-test",
        headers=_mutation_headers(),
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["deleted"] is True


# -- Tasks --

async def test_list_tasks(client):
    client._eagle_service.list_eligible_tasks.return_value = [
        {
            "id": "task-1", "summary": "Fix bug",
            "status": "running", "updated_at": "2025-01-01T00:00:00Z",
        },
    ]
    resp = await client.get(
        "/eagle/v1/tasks?url=https://example.com",
        headers=_auth_headers(),
    )
    assert resp.status == 200
    body = await resp.json()
    assert len(body["tasks"]) == 1


async def test_tasks_missing_url_returns_400(client):
    resp = await client.get("/eagle/v1/tasks", headers=_auth_headers())
    assert resp.status == 400


# -- Capture --

def _capture_metadata_dict(**overrides) -> dict:
    d = {
        "schema_version": 1,
        "request_id": "req-test-001",
        "mapping_id": "map-test",
        "url": "https://example.com/app",
        "page_title": "Test Page",
        "captured_at": "2025-01-01T00:00:00Z",
        "feedback_source": "click",
        "feedback_text": "Button is broken",
        "task_id": None,
        "viewport": {
            "css_width": 1920, "css_height": 1080,
            "device_pixel_ratio": 1.0, "browser_zoom": 1.0,
            "scroll_x": 0, "scroll_y": 0,
        },
        "target": {
            "tag": "button", "role": "button",
            "accessible_name": "Submit", "text": "Submit",
            "selector_chain": ["body", "div", "button"],
            "rect": {"x": 100, "y": 200, "width": 80, "height": 30},
            "pointer": {"x": 140, "y": 215},
        },
        "annotations": [],
    }
    d.update(overrides)
    return d


async def test_capture_multipart_creates_submission(client):
    client._eagle_service.submit_capture.return_value = {
        "submission_id": "req-test-001",
        "task_id": "task-new",
        "task_input_id": "ti-001",
        "route": "new_task",
        "status": "accepted",
        "replayed": False,
    }

    data = FormData()
    data.add_field(
        "metadata", json.dumps(_capture_metadata_dict()),
        content_type="application/json",
    )
    data.add_field(
        "screenshot", _make_png(800, 600),
        content_type="image/png", filename="screenshot.png",
    )

    resp = await client.post(
        "/eagle/v1/captures",
        data=data,
        headers=_mutation_headers(),
    )
    assert resp.status == 202
    body = await resp.json()
    assert body["submission_id"] == "req-test-001"
    assert body["route"] == "new_task"


async def test_capture_missing_metadata_returns_400(client):
    data = FormData()
    data.add_field(
        "screenshot", _make_png(),
        content_type="image/png", filename="s.png",
    )

    resp = await client.post(
        "/eagle/v1/captures",
        data=data,
        headers=_mutation_headers(),
    )
    assert resp.status == 400


async def test_capture_missing_screenshot_returns_400(client):
    data = FormData()
    data.add_field(
        "metadata", json.dumps(_capture_metadata_dict()),
        content_type="application/json",
    )

    resp = await client.post(
        "/eagle/v1/captures",
        data=data,
        headers=_mutation_headers(),
    )
    assert resp.status == 400


# -- Submission status --

async def test_submission_status_found(client):
    client._eagle_service.get_submission_status.return_value = {
        "submission_id": "sub-1",
        "status": "accepted",
        "task_id": "task-1",
        "task_status": "running",
        "task_input_id": "ti-1",
        "input_status": "pending",
        "route": "new_task",
        "created_at": "2025-01-01T00:00:00Z",
    }
    resp = await client.get(
        "/eagle/v1/submissions/sub-1", headers=_auth_headers()
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["submission_id"] == "sub-1"


async def test_submission_not_found_returns_404(client):
    resp = await client.get(
        "/eagle/v1/submissions/missing", headers=_auth_headers()
    )
    assert resp.status == 404


# -- Error mapping --

_ERROR_CASES = [
    (InvalidCapture("bad"), 400),
    (UnsupportedURL("scheme", "bad scheme"), 400),
    (PageUnregistered("gone"), 409),
    (MappingProjectMissing("no project"), 409),
    (TaskNotFeedbackable("done"), 409),
    (IdempotencyConflict("dup"), 409),
    (WrongInstance("mismatch"), 409),
    (TaskProjectMismatch("wrong"), 422),
    (MappingNotFound("missing"), 404),
    (DuplicateMapping("dup"), 409),
]


@pytest.mark.parametrize("exc,expected_status", _ERROR_CASES)
async def test_error_mapping(client, exc, expected_status):
    client._eagle_service.resolve_page.side_effect = exc
    resp = await client.get(
        "/eagle/v1/handshake?url=https://example.com",
        headers=_auth_headers(),
    )
    assert resp.status == expected_status
    body = await resp.json()
    assert "error" in body
    assert body["error"]["code"] == exc.code
    assert isinstance(body["error"]["retryable"], bool)
    assert isinstance(body["error"]["details"], dict)


# -- Request size --

async def test_oversized_content_length_returns_413():
    svc = _mock_service()
    cfg = _config(max_request_bytes=100)
    adapter = EagleHTTPAdapter(
        service=svc, config=cfg, token=_TOKEN,
        instance_id=_INSTANCE_ID, master_version=_MASTER_VERSION,
    )
    app = adapter._build_app()
    adapter._running = True
    server = TestServer(app)
    c = TestClient(server)
    await c.start_server()
    try:
        resp = await c.post(
            "/eagle/v1/page-mappings",
            data=b"x" * 200,
            headers={
                **_mutation_headers(),
                "Content-Type": "application/json",
                "Content-Length": "200",
            },
        )
        assert resp.status == 413
    finally:
        await c.close()


# -- Cache-Control --

async def test_cache_control_no_store(client):
    resp = await client.get(
        "/eagle/v1/health", headers={"Host": "127.0.0.1:8765"}
    )
    assert resp.headers.get("Cache-Control") == "no-store"


async def test_cache_control_on_authenticated_response(client):
    resp = await client.get(
        "/eagle/v1/handshake?url=https://example.com",
        headers=_auth_headers(),
    )
    assert resp.headers.get("Cache-Control") == "no-store"


async def test_cache_control_on_401_rejection(client):
    resp = await client.get(
        "/eagle/v1/handshake?url=https://example.com",
        headers={"Host": "127.0.0.1:8765"},
    )
    assert resp.status == 401
    assert resp.headers.get("Cache-Control") == "no-store"


async def test_cache_control_on_403_host_rejection(client):
    resp = await client.get(
        "/eagle/v1/health",
        headers={"Host": "evil.example.com"},
    )
    assert resp.status == 403
    assert resp.headers.get("Cache-Control") == "no-store"


async def test_cache_control_on_cors_rejection(client):
    resp = await client.get(
        "/eagle/v1/handshake?url=https://example.com",
        headers=_auth_headers(Origin="https://evil.com"),
    )
    assert resp.status == 403
    assert resp.headers.get("Cache-Control") == "no-store"
