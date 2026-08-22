"""Eagle ingress service — core business logic."""

from __future__ import annotations

import json
import logging
import re
import struct
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import aiosqlite

from master.config import ProjectConfig
from master.core.enums import TaskStatus
from master.db.store import Store
from master.eagle.config import EAGLE_DEFAULT_MAX_SCREENSHOT_BYTES
from master.eagle.errors import (
    DuplicateMapping,
    IdempotencyConflict,
    InvalidCapture,
    MappingNotFound,
    MappingProjectMissing,
    PageUnregistered,
)
from master.eagle.mappings import match_mapping
from master.eagle.models import CaptureMetadata, PageMapping
from master.eagle.storage import (
    ArtifactStorage,
    canonical_metadata_json,
    compute_payload_sha256,
    compute_screenshot_sha256,
)
from master.eagle.url_normalize import normalize_url
from master.events.bus import EventBus
from master.events.types import EventType

logger = logging.getLogger(__name__)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_ELIGIBLE_STATUSES = frozenset({
    TaskStatus.QUEUED,
    TaskStatus.PLANNING,
    TaskStatus.RUNNING,
    TaskStatus.REVIEWING,
    TaskStatus.WAITING,
})
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _make_mapping_id() -> str:
    return f"map-{uuid4().hex[:8]}"


def _validate_request_id(request_id: str) -> None:
    if not _UUID_RE.match(request_id):
        raise InvalidCapture(
            f"request_id must be a canonical UUID, got {request_id!r}"
        )


def validate_png(data: bytes) -> tuple[int, int]:
    if len(data) < 24:
        raise InvalidCapture("PNG data too short")
    if data[:8] != _PNG_SIGNATURE:
        raise InvalidCapture("Not a valid PNG file")
    if len(data) > EAGLE_DEFAULT_MAX_SCREENSHOT_BYTES:
        raise InvalidCapture(
            f"Screenshot exceeds {EAGLE_DEFAULT_MAX_SCREENSHOT_BYTES} bytes"
        )
    chunk_type = data[12:16]
    if chunk_type != b"IHDR":
        raise InvalidCapture("Missing IHDR chunk")
    width, height = struct.unpack(">II", data[16:24])
    if width > 12000 or height > 12000:
        raise InvalidCapture(
            f"Image dimensions {width}x{height} exceed 12000px limit"
        )
    return width, height


def _metadata_to_dict(meta: CaptureMetadata) -> dict:
    return {
        "schema_version": meta.schema_version,
        "request_id": meta.request_id,
        "mapping_id": meta.mapping_id,
        "url": meta.url,
        "page_title": meta.page_title,
        "captured_at": meta.captured_at,
        "feedback_source": meta.feedback_source,
        "feedback_text": meta.feedback_text,
        "task_id": meta.task_id,
        "viewport": {
            "css_width": meta.viewport.css_width,
            "css_height": meta.viewport.css_height,
            "device_pixel_ratio": meta.viewport.device_pixel_ratio,
            "browser_zoom": meta.viewport.browser_zoom,
            "scroll_x": meta.viewport.scroll_x,
            "scroll_y": meta.viewport.scroll_y,
        },
        "target": {
            "tag": meta.target.tag,
            "role": meta.target.role,
            "accessible_name": meta.target.accessible_name,
            "text": meta.target.text,
            "selector_chain": list(meta.target.selector_chain),
            "rect": {
                "x": meta.target.rect.x,
                "y": meta.target.rect.y,
                "width": meta.target.rect.width,
                "height": meta.target.rect.height,
            },
            "pointer": {
                "x": meta.target.pointer.x,
                "y": meta.target.pointer.y,
            },
        },
        "annotations": list(meta.annotations),
    }


class EagleIngressService:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        storage: ArtifactStorage,
        projects: tuple[ProjectConfig, ...],
        data_dir: Path,
    ) -> None:
        self._store = store
        self._bus = bus
        self._storage = storage
        self._project_names = frozenset(p.name for p in projects)
        self._data_dir = data_dir

    def _validate_project(self, project: str) -> None:
        if project not in self._project_names:
            raise MappingProjectMissing(
                f"Unknown project: {project!r}"
            )

    async def _require_mapping(self, mapping_id: str) -> None:
        row = await self._store.fetch_one(
            "SELECT id FROM page_mappings WHERE id = ?",
            (mapping_id,),
        )
        if row is None:
            raise MappingNotFound(
                f"Mapping {mapping_id!r} not found"
            )

    async def resolve_page(self, raw_url: str) -> PageMapping | None:
        nurl = normalize_url(raw_url)
        rows = await self._store.fetch_all(
            "SELECT * FROM page_mappings "
            "WHERE origin = ? AND deleted_at IS NULL",
            (nurl.origin,),
        )
        mappings = [_row_to_mapping(r) for r in rows]
        return match_mapping(nurl.path, mappings)

    async def list_mappings(self, raw_url: str) -> list[PageMapping]:
        nurl = normalize_url(raw_url)
        rows = await self._store.fetch_all(
            "SELECT * FROM page_mappings "
            "WHERE origin = ? AND deleted_at IS NULL",
            (nurl.origin,),
        )
        return [_row_to_mapping(r) for r in rows]

    async def create_mapping(
        self, raw_url: str, path_prefix: str, project: str
    ) -> PageMapping:
        self._validate_project(project)
        nurl = normalize_url(raw_url)
        now = _now_iso()
        mapping_id = _make_mapping_id()
        try:
            await self._store.execute(
                "INSERT INTO page_mappings "
                "(id, origin, path_prefix, project, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (mapping_id, nurl.origin, path_prefix,
                 project, now, now),
            )
        except aiosqlite.IntegrityError as exc:
            raise DuplicateMapping(
                f"Active mapping already exists for "
                f"{nurl.origin}{path_prefix}"
            ) from exc
        return PageMapping(
            id=mapping_id,
            origin=nurl.origin,
            path_prefix=path_prefix,
            project=project,
            created_at=now,
            updated_at=now,
        )

    async def update_mapping(
        self, mapping_id: str, raw_url: str,
        path_prefix: str, project: str,
    ) -> PageMapping:
        self._validate_project(project)
        await self._require_mapping(mapping_id)
        nurl = normalize_url(raw_url)
        now = _now_iso()
        new_id = _make_mapping_id()
        async with self._store.transaction():
            await self._store.execute(
                "UPDATE page_mappings "
                "SET deleted_at = ?, updated_at = ? WHERE id = ?",
                (now, now, mapping_id),
            )
            await self._store.execute(
                "INSERT INTO page_mappings "
                "(id, origin, path_prefix, project, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (new_id, nurl.origin, path_prefix,
                 project, now, now),
            )
        return PageMapping(
            id=new_id,
            origin=nurl.origin,
            path_prefix=path_prefix,
            project=project,
            created_at=now,
            updated_at=now,
        )

    async def delete_mapping(self, mapping_id: str) -> None:
        await self._require_mapping(mapping_id)
        now = _now_iso()
        await self._store.execute(
            "UPDATE page_mappings "
            "SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (now, now, mapping_id),
        )

    async def list_eligible_tasks(self, raw_url: str) -> list[dict]:
        mapping = await self.resolve_page(raw_url)
        if mapping is None:
            return []
        placeholders = ",".join("?" for _ in _ELIGIBLE_STATUSES)
        rows = await self._store.fetch_all(
            "SELECT id, summary, status, updated_at FROM tasks "
            f"WHERE project = ? AND status IN ({placeholders}) "
            "ORDER BY updated_at DESC",
            (mapping.project, *_ELIGIBLE_STATUSES),
        )
        return [
            {
                "id": r["id"], "summary": r["summary"],
                "status": r["status"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    async def submit_capture(
        self,
        metadata: CaptureMetadata,
        screenshot_data: bytes,
    ) -> dict:
        _validate_request_id(metadata.request_id)
        validate_png(screenshot_data)

        submission_id = metadata.request_id
        screenshot_sha = compute_screenshot_sha256(screenshot_data)
        meta_dict = _metadata_to_dict(metadata)
        meta_json = canonical_metadata_json(meta_dict)
        payload_sha = compute_payload_sha256(meta_json, screenshot_sha)

        # Idempotency check (before staging)
        existing = await self._store.fetch_one(
            "SELECT * FROM eagle_captures WHERE id = ?",
            (submission_id,),
        )
        if existing is not None:
            if existing["payload_sha256"] == payload_sha:
                return _capture_response(existing, replayed=True)
            raise IdempotencyConflict(
                f"Request {submission_id} already submitted "
                f"with different payload"
            )

        # Re-resolve mapping
        nurl = normalize_url(metadata.url)
        rows = await self._store.fetch_all(
            "SELECT * FROM page_mappings "
            "WHERE origin = ? AND deleted_at IS NULL",
            (nurl.origin,),
        )
        mappings = [_row_to_mapping(r) for r in rows]
        mapping = match_mapping(nurl.path, mappings)
        if mapping is None or mapping.id != metadata.mapping_id:
            raise PageUnregistered(
                f"Mapping {metadata.mapping_id} no longer active "
                f"for {metadata.url}"
            )

        now = _now_iso()
        artifact_dir = str(Path("submissions") / submission_id)
        finalize_meta = {
            **meta_dict,
            "screenshot_sha256": screenshot_sha,
            "screenshot_bytes": len(screenshot_data),
        }

        events = []
        async with self._store.transaction():
            await self._store.execute(
                "INSERT INTO eagle_captures "
                "(id, payload_sha256, project, mapping_id, source_url, "
                "page_title, artifact_dir, screenshot_sha256, "
                "screenshot_bytes, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (submission_id, payload_sha, mapping.project,
                 mapping.id, metadata.url, metadata.page_title,
                 artifact_dir, screenshot_sha, len(screenshot_data),
                 "accepted", now, now),
            )
            ev = await self._bus.record(
                EventType.EAGLE_CAPTURE_ACCEPTED,
                project=mapping.project,
                data={"submission_id": submission_id},
            )
            events = [ev]

        # Stage + finalize (after commit)
        staging_path = await self._storage.stage_screenshot(
            submission_id, screenshot_data
        )
        await self._storage.finalize(
            submission_id, staging_path, finalize_meta
        )

        # Write inbox file so the master input queue picks up this
        # capture like any other queued input (`master send`).
        inbox_dir = self._data_dir / "state" / "inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)
        inbox_id = uuid4().hex
        text = (
            f"{mapping.project}: {metadata.feedback_text}\n"
            f"[eagle-capture: {submission_id}]"
        )
        tmp = inbox_dir / f".{inbox_id}.tmp"
        dest = inbox_dir / f"{inbox_id}.json"
        tmp.write_text(json.dumps({"text": text}) + "\n", encoding="utf-8")
        tmp.replace(dest)

        # Publish events (non-fatal after commit)
        for ev in events:
            try:
                await self._bus.publish(ev)
            except Exception:
                logger.exception(
                    "event publish failed for submission %s",
                    submission_id,
                )

        return {
            "submission_id": submission_id,
            "status": "accepted",
            "replayed": False,
        }

    async def get_submission_status(
        self, submission_id: str
    ) -> dict | None:
        row = await self._store.fetch_one(
            "SELECT * FROM eagle_captures WHERE id = ?",
            (submission_id,),
        )
        if row is None:
            return None
        return {
            "submission_id": row["id"],
            "status": row["status"],
            "created_at": row["created_at"],
        }


def _row_to_mapping(row) -> PageMapping:
    return PageMapping(
        id=row["id"],
        origin=row["origin"],
        path_prefix=row["path_prefix"],
        project=row["project"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        deleted_at=row.get("deleted_at"),
    )


def _capture_response(row, *, replayed: bool) -> dict:
    return {
        "submission_id": row["id"],
        "status": row["status"],
        "replayed": replayed,
    }
