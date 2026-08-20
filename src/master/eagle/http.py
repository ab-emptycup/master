"""Eagle HTTP adapter — thin transport layer over EagleIngressService."""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
from pathlib import Path
from uuid import uuid4

from aiohttp import web
from aiohttp.web import middleware

from master.eagle import EAGLE_API_VERSION, EAGLE_SCHEMA_VERSION
from master.eagle.config import (
    EAGLE_BIND_HOST,
    EAGLE_DEFAULT_MAX_METADATA_BYTES,
    EagleConfig,
)
from master.eagle.errors import (
    DuplicateMapping,
    EagleError,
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
from master.eagle.models import (
    CaptureMetadata,
    ElementDescriptor,
    Point,
    Rect,
    Viewport,
)
from master.eagle.service import EagleIngressService

log = logging.getLogger(__name__)

_LOOPBACK_RE = re.compile(
    r"^(127\.\d{1,3}\.\d{1,3}\.\d{1,3}|localhost|\[::1\])(:\d+)?$"
)
_MUTATION_METHODS = frozenset({"POST", "PUT", "DELETE"})
_ALLOWED_CORS_HEADERS = frozenset({
    "authorization", "content-type", "x-master-instance-id",
})
_ALLOWED_CORS_HEADERS_STR = "Authorization, Content-Type, X-Master-Instance-ID"

_ERROR_STATUS_MAP: dict[type[EagleError], int] = {
    InvalidCapture: 400,
    UnsupportedURL: 400,
    PageUnregistered: 409,
    MappingProjectMissing: 409,
    TaskNotFeedbackable: 409,
    IdempotencyConflict: 409,
    WrongInstance: 409,
    TaskProjectMismatch: 422,
    MappingNotFound: 404,
    DuplicateMapping: 409,
}


def _error_response(
    status: int, code: str, message: str, *, retryable: bool = False,
) -> web.Response:
    body = {
        "error": {
            "code": code,
            "message": message,
            "retryable": retryable,
            "details": {},
        }
    }
    resp = web.json_response(body, status=status)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _is_health(path: str) -> bool:
    return path == "/eagle/v1/health"


async def ensure_credentials(data_dir: Path) -> tuple[str, str]:
    """Create token and instance-id files if missing. Return (token, instance_id)."""
    eagle_dir = data_dir / "eagle"
    eagle_dir.mkdir(parents=True, exist_ok=True)

    token_path = eagle_dir / "adapter-token"
    if token_path.exists():
        token = token_path.read_text().strip()
    else:
        token = os.urandom(32).hex()
        fd = os.open(str(token_path), os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
        try:
            os.write(fd, token.encode())
        finally:
            os.close(fd)

    instance_path = eagle_dir / "instance-id"
    if instance_path.exists():
        instance_id = instance_path.read_text().strip()
    else:
        instance_id = str(uuid4())
        instance_path.write_text(instance_id)

    return token, instance_id


class EagleHTTPAdapter:
    def __init__(
        self,
        service: EagleIngressService,
        config: EagleConfig,
        token: str,
        instance_id: str,
        master_version: str,
        project_names: tuple[str, ...] = (),
    ) -> None:
        self._service = service
        self._config = config
        self._token = token
        self._instance_id = instance_id
        self._master_version = master_version
        self._project_names = project_names
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._running = False
        self._allowed_origins = frozenset(
            f"chrome-extension://{eid}" for eid in config.allowed_extension_ids
        )

    @property
    def running(self) -> bool:
        return self._running

    def _build_app(self) -> web.Application:
        app = web.Application(
            middlewares=[
                self._cache_control_middleware,
                self._size_limit_middleware,
                self._host_validation_middleware,
                self._cors_middleware,
                self._auth_middleware,
                self._instance_validation_middleware,
            ],
            client_max_size=self._config.max_request_bytes,
        )
        r = app.router
        r.add_get("/eagle/v1/health", self._handle_health)
        r.add_get("/eagle/v1/handshake", self._handle_handshake)
        r.add_get("/eagle/v1/page-mappings", self._handle_list_mappings)
        r.add_post("/eagle/v1/page-mappings", self._handle_create_mapping)
        r.add_put("/eagle/v1/page-mappings/{id}", self._handle_update_mapping)
        r.add_delete(
            "/eagle/v1/page-mappings/{id}", self._handle_delete_mapping
        )
        r.add_get("/eagle/v1/tasks", self._handle_tasks)
        r.add_post("/eagle/v1/captures", self._handle_capture)
        r.add_get(
            "/eagle/v1/submissions/{id}", self._handle_submission_status
        )
        r.add_route("OPTIONS", "/eagle/v1/{tail:.*}", self._handle_options)
        return app

    async def start(self) -> None:
        if self._running:
            return
        self._app = self._build_app()
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        try:
            self._site = web.TCPSite(
                self._runner, EAGLE_BIND_HOST, self._config.port,
            )
            await self._site.start()
            self._running = True
            log.info(
                "Eagle HTTP adapter listening on %s:%d",
                EAGLE_BIND_HOST, self._config.port,
            )
        except OSError:
            await self._runner.cleanup()
            self._runner = None
            self._app = None
            raise

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._site:
            await self._site.stop()
            self._site = None
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        self._app = None

    # -- Middleware --

    @middleware
    async def _cache_control_middleware(self, request: web.Request, handler):
        resp = await handler(request)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @middleware
    async def _size_limit_middleware(self, request: web.Request, handler):
        cl = request.content_length
        if cl is not None and cl > self._config.max_request_bytes:
            return _error_response(
                413, "request_too_large", "Request body too large"
            )
        return await handler(request)

    @middleware
    async def _host_validation_middleware(self, request: web.Request, handler):
        host = request.host
        if not _LOOPBACK_RE.match(host):
            return _error_response(
                403, "forbidden_host", "Non-loopback Host rejected"
            )
        return await handler(request)

    @middleware
    async def _cors_middleware(self, request: web.Request, handler):
        origin = request.headers.get("Origin")

        if request.method == "OPTIONS":
            if not origin or origin not in self._allowed_origins:
                return _error_response(
                    403, "disallowed_origin", "Origin not allowed"
                )
            req_method = request.headers.get(
                "Access-Control-Request-Method", ""
            )
            if req_method not in {"GET", "POST", "PUT", "DELETE"}:
                return _error_response(
                    403, "disallowed_method", "Method not allowed"
                )
            raw_headers = request.headers.get(
                "Access-Control-Request-Headers", ""
            )
            if raw_headers:
                requested = {h.strip().lower() for h in raw_headers.split(",")}
                if not requested <= _ALLOWED_CORS_HEADERS:
                    return _error_response(
                        403, "disallowed_headers", "Requested headers not allowed"
                    )
            resp = web.Response(status=204)
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Methods"] = (
                "GET, POST, PUT, DELETE, OPTIONS"
            )
            resp.headers["Access-Control-Allow-Headers"] = (
                _ALLOWED_CORS_HEADERS_STR
            )
            resp.headers["Access-Control-Max-Age"] = "3600"
            resp.headers["Vary"] = "Origin"
            return resp

        # Non-OPTIONS: reject disallowed origin BEFORE running handler
        if origin and origin not in self._allowed_origins:
            return _error_response(
                403, "disallowed_origin", "Origin not allowed"
            )

        resp = await handler(request)
        if origin and origin in self._allowed_origins:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
        return resp

    @middleware
    async def _auth_middleware(self, request: web.Request, handler):
        if _is_health(request.path) or request.method == "OPTIONS":
            return await handler(request)

        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return _error_response(
                401, "unauthorized", "Missing or invalid bearer token"
            )

        provided = auth[7:]
        if not hmac.compare_digest(provided, self._token):
            return _error_response(
                401, "unauthorized", "Missing or invalid bearer token"
            )

        return await handler(request)

    @middleware
    async def _instance_validation_middleware(
        self, request: web.Request, handler,
    ):
        if request.method in _MUTATION_METHODS and request.method != "OPTIONS":
            instance = request.headers.get("X-Master-Instance-ID")
            if not instance:
                return _error_response(
                    409, "wrong_instance",
                    "Missing X-Master-Instance-ID header",
                )
            if not hmac.compare_digest(instance, self._instance_id):
                return _error_response(
                    409, "wrong_instance", "Instance ID mismatch",
                    retryable=True,
                )
        return await handler(request)

    # -- Route handlers --

    async def _handle_health(self, _request: web.Request) -> web.Response:
        if not self._running:
            return _error_response(503, "unavailable", "Adapter not ready")
        return web.json_response(
            {"status": "ok", "api_version": EAGLE_API_VERSION}
        )

    async def _handle_options(self, _request: web.Request) -> web.Response:
        return web.Response(status=204)

    async def _handle_handshake(self, request: web.Request) -> web.Response:
        url = request.query.get("url")
        if not url:
            return _error_response(
                400, "missing_url", "Query parameter 'url' is required"
            )
        try:
            page = await self._service.resolve_page(url)
            return web.json_response({
                "schema_version": EAGLE_SCHEMA_VERSION,
                "api_version": EAGLE_API_VERSION,
                "master_version": self._master_version,
                "instance_id": self._instance_id,
                "capabilities": {
                    "screenshots": True,
                    "annotations": ["rectangle", "arrow", "freehand"],
                    "speech_transcript": True,
                    "task_feedback": True,
                },
                "page": _mapping_dict(page) if page else None,
                "projects": list(self._project_names),
            })
        except EagleError as exc:
            return _eagle_error_response(exc)

    async def _handle_list_mappings(self, request: web.Request) -> web.Response:
        url = request.query.get("url")
        if not url:
            return _error_response(
                400, "missing_url", "Query parameter 'url' is required"
            )
        try:
            mappings = await self._service.list_mappings(url)
            return web.json_response({
                "mappings": [_mapping_dict(m) for m in mappings],
            })
        except EagleError as exc:
            return _eagle_error_response(exc)

    async def _handle_create_mapping(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return _error_response(400, "invalid_json", "Invalid JSON body")
        url = body.get("url")
        path_prefix = body.get("path_prefix", "/")
        project = body.get("project")
        if not url or not project:
            return _error_response(
                400, "missing_fields",
                "Fields 'url' and 'project' are required",
            )
        try:
            mapping = await self._service.create_mapping(
                url, path_prefix, project
            )
            return web.json_response(_mapping_dict(mapping), status=201)
        except EagleError as exc:
            return _eagle_error_response(exc)

    async def _handle_update_mapping(self, request: web.Request) -> web.Response:
        mapping_id = request.match_info["id"]
        try:
            body = await request.json()
        except Exception:
            return _error_response(400, "invalid_json", "Invalid JSON body")
        url = body.get("url")
        path_prefix = body.get("path_prefix", "/")
        project = body.get("project")
        if not url or not project:
            return _error_response(
                400, "missing_fields",
                "Fields 'url' and 'project' are required",
            )
        try:
            mapping = await self._service.update_mapping(
                mapping_id, url, path_prefix, project
            )
            return web.json_response(_mapping_dict(mapping))
        except EagleError as exc:
            return _eagle_error_response(exc)

    async def _handle_delete_mapping(self, request: web.Request) -> web.Response:
        mapping_id = request.match_info["id"]
        try:
            await self._service.delete_mapping(mapping_id)
            return web.json_response({"deleted": True})
        except EagleError as exc:
            return _eagle_error_response(exc)

    async def _handle_tasks(self, request: web.Request) -> web.Response:
        url = request.query.get("url")
        if not url:
            return _error_response(
                400, "missing_url", "Query parameter 'url' is required"
            )
        try:
            tasks = await self._service.list_eligible_tasks(url)
            return web.json_response({"tasks": tasks})
        except EagleError as exc:
            return _eagle_error_response(exc)

    async def _handle_capture(self, request: web.Request) -> web.Response:
        content_type = request.content_type
        if not content_type or "multipart" not in content_type:
            return _error_response(
                400, "invalid_content_type", "Expected multipart/form-data"
            )

        metadata_json: bytes | None = None
        screenshot_data: bytes | None = None

        try:
            reader = await request.multipart()
            async for part in reader:
                name = part.name
                if name == "metadata":
                    raw = await part.read(decode=False)
                    if len(raw) > EAGLE_DEFAULT_MAX_METADATA_BYTES:
                        return _error_response(
                            400, "metadata_too_large",
                            "Metadata exceeds 256 KiB",
                        )
                    metadata_json = raw
                elif name == "screenshot":
                    part_ct = part.headers.get("Content-Type", "")
                    if part_ct and "png" not in part_ct:
                        return _error_response(
                            415, "unsupported_media_type",
                            "Screenshot must be PNG",
                        )
                    screenshot_data = await part.read(decode=False)
                else:
                    await part.read(decode=False)
        except web.HTTPRequestEntityTooLarge:
            return _error_response(
                413, "request_too_large", "Request body too large"
            )
        except Exception:
            return _error_response(
                400, "invalid_multipart", "Malformed multipart body"
            )

        if metadata_json is None:
            return _error_response(
                400, "missing_metadata", "Missing 'metadata' part"
            )
        if screenshot_data is None:
            return _error_response(
                400, "missing_screenshot", "Missing 'screenshot' part"
            )

        try:
            meta_dict = json.loads(metadata_json)
        except json.JSONDecodeError:
            return _error_response(
                400, "invalid_json", "Metadata is not valid JSON"
            )

        try:
            metadata = _parse_capture_metadata(meta_dict)
        except (KeyError, TypeError, ValueError) as exc:
            return _error_response(400, "invalid_capture", str(exc))

        try:
            result = await self._service.submit_capture(metadata, screenshot_data)
            return web.json_response(result, status=202)
        except EagleError as exc:
            return _eagle_error_response(exc)

    async def _handle_submission_status(
        self, request: web.Request,
    ) -> web.Response:
        submission_id = request.match_info["id"]
        try:
            result = await self._service.get_submission_status(submission_id)
            if result is None:
                return _error_response(404, "not_found", "Submission not found")
            return web.json_response(result)
        except EagleError as exc:
            return _eagle_error_response(exc)


def _mapping_dict(m) -> dict:
    if m is None:
        return {}
    return {
        "id": m.id,
        "origin": m.origin,
        "path_prefix": m.path_prefix,
        "project": m.project,
        "created_at": m.created_at,
        "updated_at": m.updated_at,
    }


def _eagle_error_response(exc: EagleError) -> web.Response:
    status = _ERROR_STATUS_MAP.get(type(exc), 500)
    return _error_response(
        status, exc.code, exc.message, retryable=exc.retryable
    )


def _parse_capture_metadata(d: dict) -> CaptureMetadata:
    vp = d["viewport"]
    tgt = d["target"]
    rect = tgt["rect"]
    ptr = tgt["pointer"]
    return CaptureMetadata(
        schema_version=int(d["schema_version"]),
        request_id=str(d["request_id"]),
        mapping_id=str(d["mapping_id"]),
        url=str(d["url"]),
        page_title=str(d["page_title"]),
        captured_at=str(d["captured_at"]),
        feedback_source=str(d["feedback_source"]),
        feedback_text=str(d["feedback_text"]),
        task_id=d.get("task_id"),
        viewport=Viewport(
            css_width=int(vp["css_width"]),
            css_height=int(vp["css_height"]),
            device_pixel_ratio=float(vp["device_pixel_ratio"]),
            browser_zoom=float(vp["browser_zoom"]),
            scroll_x=float(vp["scroll_x"]),
            scroll_y=float(vp["scroll_y"]),
        ),
        target=ElementDescriptor(
            tag=str(tgt["tag"]),
            role=tgt.get("role"),
            accessible_name=tgt.get("accessible_name"),
            text=tgt.get("text"),
            selector_chain=tuple(str(s) for s in tgt["selector_chain"]),
            rect=Rect(
                x=float(rect["x"]),
                y=float(rect["y"]),
                width=float(rect["width"]),
                height=float(rect["height"]),
            ),
            pointer=Point(x=float(ptr["x"]), y=float(ptr["y"])),
        ),
        annotations=tuple(d.get("annotations", ())),
    )
