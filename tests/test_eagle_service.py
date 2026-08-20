"""Tests for EagleIngressService."""

from __future__ import annotations

import struct
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from master.config import ProjectConfig
from master.core.enums import TaskStatus
from master.db.schema import initialize
from master.db.store import Store
from master.eagle.errors import (
    DuplicateMapping,
    IdempotencyConflict,
    InvalidCapture,
    MappingNotFound,
    MappingProjectMissing,
    PageUnregistered,
    TaskNotFeedbackable,
    TaskProjectMismatch,
)
from master.eagle.models import (
    CaptureMetadata,
    ElementDescriptor,
    Point,
    Rect,
    Viewport,
)
from master.eagle.service import EagleIngressService, validate_png
from master.eagle.storage import (
    ArtifactStorage,
    canonical_metadata_json,
    compute_payload_sha256,
    compute_screenshot_sha256,
)
from master.events.bus import EventBus


def _make_png(width: int = 1, height: int = 1) -> bytes:
    """Build a minimal valid PNG with the given IHDR dimensions."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = (
        struct.pack(">II", width, height)
        + b"\x08\x02\x00\x00\x00"
    )
    ihdr_len = struct.pack(">I", len(ihdr_data))
    ihdr = ihdr_len + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    iend = b"\x00\x00\x00\x00IEND\xaeB`\x82"
    return sig + ihdr + iend


_TEST_PNG = _make_png(800, 600)

_PROJECTS = (
    ProjectConfig(name="myproj", path=Path("/tmp/myproj")),
    ProjectConfig(name="other", path=Path("/tmp/other")),
)


def _canonical_uuid() -> str:
    return str(uuid4())


def _mock_storage() -> ArtifactStorage:
    s = MagicMock(spec=ArtifactStorage)
    s.stage_screenshot = AsyncMock(
        return_value=Path("/tmp/staging/.test-123")
    )
    s.finalize = AsyncMock(
        return_value=Path("submissions/test-sub")
    )
    s.remove_staging = AsyncMock()
    s.remove_submission = AsyncMock()
    return s


def _make_metadata(
    *,
    request_id: str | None = None,
    mapping_id: str = "map-test0001",
    url: str = "https://example.com/app",
    task_id: str | None = None,
    feedback_text: str = "Button is broken",
) -> CaptureMetadata:
    return CaptureMetadata(
        schema_version=1,
        request_id=request_id or _canonical_uuid(),
        mapping_id=mapping_id,
        url=url,
        page_title="Test Page",
        captured_at="2025-01-01T00:00:00Z",
        feedback_source="click",
        feedback_text=feedback_text,
        task_id=task_id,
        viewport=Viewport(
            css_width=1920, css_height=1080,
            device_pixel_ratio=1.0,
            browser_zoom=1.0, scroll_x=0, scroll_y=0,
        ),
        target=ElementDescriptor(
            tag="button", role="button",
            accessible_name="Submit",
            text="Submit",
            selector_chain=("body", "div", "button"),
            rect=Rect(x=100, y=200, width=80, height=30),
            pointer=Point(x=140, y=215),
        ),
        annotations=(),
    )


@pytest.fixture
async def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    yield s
    await s.close()


@pytest.fixture
def bus(store: Store) -> EventBus:
    return EventBus(store)


@pytest.fixture
def storage() -> ArtifactStorage:
    return _mock_storage()


@pytest.fixture
def service(
    store: Store, bus: EventBus, storage: ArtifactStorage
) -> EagleIngressService:
    return EagleIngressService(store, bus, storage, _PROJECTS)


async def _insert_mapping(
    store: Store,
    mapping_id: str = "map-test0001",
    origin: str = "https://example.com",
    path_prefix: str = "/app",
    project: str = "myproj",
) -> None:
    now = "2025-01-01T00:00:00+00:00"
    await store.execute(
        "INSERT INTO page_mappings "
        "(id, origin, path_prefix, project, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (mapping_id, origin, path_prefix, project, now, now),
    )


async def _insert_task(
    store: Store, task_id: str,
    project: str = "myproj", status: str = "running",
) -> None:
    now = "2025-01-01T00:00:00+00:00"
    await store.execute(
        "INSERT INTO tasks "
        "(id, project, status, kind, summary, "
        "created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (task_id, project, status, "feature",
         "test task", now, now),
    )


# --- PNG validation ---

class TestValidatePng:
    def test_valid_png(self) -> None:
        w, h = validate_png(_TEST_PNG)
        assert w == 800
        assert h == 600

    def test_non_png_rejected(self) -> None:
        with pytest.raises(InvalidCapture, match="Not a valid PNG"):
            validate_png(b"GIF89a" + b"\x00" * 20)

    def test_too_short(self) -> None:
        with pytest.raises(InvalidCapture, match="too short"):
            validate_png(b"\x89PNG\r\n\x1a\n")

    def test_oversized(self) -> None:
        data = _make_png() + b"\x00" * (
            12_582_913 - len(_make_png())
        )
        assert len(data) > 12_582_912
        with pytest.raises(InvalidCapture, match="exceeds"):
            validate_png(data)

    def test_oversized_dimensions(self) -> None:
        big = _make_png(13000, 1)
        with pytest.raises(InvalidCapture, match="12000px"):
            validate_png(big)

    def test_missing_ihdr(self) -> None:
        sig = b"\x89PNG\r\n\x1a\n"
        fake = sig + b"\x00\x00\x00\x00XXXX" + b"\x00" * 8
        with pytest.raises(InvalidCapture, match="IHDR"):
            validate_png(fake)


# --- Request ID validation ---

class TestRequestIdValidation:
    @pytest.mark.asyncio
    async def test_path_traversal_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        meta = _make_metadata(
            request_id="../../../evil-escape"
        )
        with pytest.raises(InvalidCapture, match="canonical UUID"):
            await service.submit_capture(meta, _TEST_PNG)

    @pytest.mark.asyncio
    async def test_non_uuid_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        meta = _make_metadata(request_id="not-a-uuid")
        with pytest.raises(InvalidCapture, match="canonical UUID"):
            await service.submit_capture(meta, _TEST_PNG)

    @pytest.mark.asyncio
    async def test_uppercase_uuid_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        rid = str(uuid4()).upper()
        meta = _make_metadata(request_id=rid)
        with pytest.raises(InvalidCapture, match="canonical UUID"):
            await service.submit_capture(meta, _TEST_PNG)

    @pytest.mark.asyncio
    async def test_hex_without_dashes_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        meta = _make_metadata(request_id=uuid4().hex)
        with pytest.raises(InvalidCapture, match="canonical UUID"):
            await service.submit_capture(meta, _TEST_PNG)


# --- Mapping CRUD ---

class TestMappingCrud:
    @pytest.mark.asyncio
    async def test_create_and_resolve(
        self, service: EagleIngressService, store: Store
    ) -> None:
        mapping = await service.create_mapping(
            "https://example.com/app", "/app", "myproj"
        )
        assert mapping.origin == "https://example.com"
        assert mapping.path_prefix == "/app"
        assert mapping.project == "myproj"
        assert mapping.id.startswith("map-")

        resolved = await service.resolve_page(
            "https://example.com/app/page"
        )
        assert resolved is not None
        assert resolved.id == mapping.id

    @pytest.mark.asyncio
    async def test_resolve_no_match(
        self, service: EagleIngressService
    ) -> None:
        result = await service.resolve_page(
            "https://example.com/no-match"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_list_mappings(
        self, service: EagleIngressService
    ) -> None:
        await service.create_mapping(
            "https://example.com/a", "/a", "myproj"
        )
        await service.create_mapping(
            "https://example.com/b", "/b", "myproj"
        )
        result = await service.list_mappings(
            "https://example.com/"
        )
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_update_mapping(
        self, service: EagleIngressService, store: Store
    ) -> None:
        original = await service.create_mapping(
            "https://example.com/old", "/old", "myproj"
        )
        updated = await service.update_mapping(
            original.id, "https://example.com/new",
            "/new", "myproj",
        )
        assert updated.id != original.id
        assert updated.path_prefix == "/new"

        old_row = await store.fetch_one(
            "SELECT deleted_at FROM page_mappings WHERE id = ?",
            (original.id,),
        )
        assert old_row["deleted_at"] is not None

    @pytest.mark.asyncio
    async def test_delete_mapping(
        self, service: EagleIngressService, store: Store
    ) -> None:
        mapping = await service.create_mapping(
            "https://example.com/del", "/del", "myproj"
        )
        await service.delete_mapping(mapping.id)

        row = await store.fetch_one(
            "SELECT deleted_at FROM page_mappings WHERE id = ?",
            (mapping.id,),
        )
        assert row["deleted_at"] is not None

        result = await service.resolve_page(
            "https://example.com/del/page"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_unknown_project_rejected(
        self, service: EagleIngressService
    ) -> None:
        with pytest.raises(MappingProjectMissing, match="Unknown"):
            await service.create_mapping(
                "https://example.com/x", "/x", "nonexistent"
            )

    @pytest.mark.asyncio
    async def test_duplicate_origin_prefix_rejected(
        self, service: EagleIngressService
    ) -> None:
        await service.create_mapping(
            "https://example.com/dup", "/dup", "myproj"
        )
        with pytest.raises(DuplicateMapping):
            await service.create_mapping(
                "https://example.com/dup", "/dup", "myproj"
            )

    @pytest.mark.asyncio
    async def test_update_missing_mapping_rejected(
        self, service: EagleIngressService
    ) -> None:
        with pytest.raises(MappingNotFound):
            await service.update_mapping(
                "map-nonexist",
                "https://example.com/x", "/x", "myproj",
            )

    @pytest.mark.asyncio
    async def test_delete_missing_mapping_rejected(
        self, service: EagleIngressService
    ) -> None:
        with pytest.raises(MappingNotFound):
            await service.delete_mapping("map-nonexist")


# --- Task queries ---

class TestTaskQueries:
    @pytest.mark.asyncio
    async def test_eligible_tasks(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await service.create_mapping(
            "https://example.com/app", "/app", "myproj"
        )
        await _insert_task(store, "task-001", status="running")
        await _insert_task(store, "task-002", status="queued")
        await _insert_task(store, "task-done", status="done")

        result = await service.list_eligible_tasks(
            "https://example.com/app/page"
        )
        ids = [t["id"] for t in result]
        assert "task-001" in ids
        assert "task-002" in ids
        assert "task-done" not in ids

    @pytest.mark.asyncio
    async def test_no_mapping_returns_empty(
        self, service: EagleIngressService
    ) -> None:
        result = await service.list_eligible_tasks(
            "https://unmapped.com/"
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_integrating_filtered(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await service.create_mapping(
            "https://example.com/app", "/app", "myproj"
        )
        await _insert_task(
            store, "task-integ", status="integrating"
        )

        result = await service.list_eligible_tasks(
            "https://example.com/app/page"
        )
        assert all(t["id"] != "task-integ" for t in result)


# --- New task submission ---

class TestNewTaskSubmission:
    @pytest.mark.asyncio
    async def test_new_task_created(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        meta = _make_metadata()

        result = await service.submit_capture(meta, _TEST_PNG)

        assert result["route"] == "new_task"
        assert result["status"] == "accepted"
        assert result["replayed"] is False
        assert result["task_id"]
        assert result["task_input_id"]

        task = await store.fetch_one(
            "SELECT * FROM tasks WHERE id = ?",
            (result["task_id"],),
        )
        assert task is not None
        assert task["project"] == "myproj"
        assert task["status"] == "queued"

        ti = await store.fetch_one(
            "SELECT * FROM task_inputs WHERE id = ?",
            (result["task_input_id"],),
        )
        assert ti is not None
        assert ti["kind"] == "initial"
        assert ti["source"] == "eagle"

        sub = await store.fetch_one(
            "SELECT * FROM eagle_submissions WHERE id = ?",
            (result["submission_id"],),
        )
        assert sub is not None
        assert sub["route"] == "new_task"

    @pytest.mark.asyncio
    async def test_events_recorded(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        meta = _make_metadata()
        result = await service.submit_capture(meta, _TEST_PNG)

        events = await store.fetch_all(
            "SELECT * FROM events WHERE task_id = ? ORDER BY id",
            (result["task_id"],),
        )
        types = [e["type"] for e in events]
        assert "eagle_capture_accepted" in types
        assert "task_created" in types


# --- Feedback submission ---

class TestFeedbackSubmission:
    @pytest.mark.asyncio
    async def test_feedback_accepted(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        await _insert_task(store, "task-fb-001", status="running")
        meta = _make_metadata(task_id="task-fb-001")

        result = await service.submit_capture(meta, _TEST_PNG)

        assert result["route"] == "task_feedback"
        assert result["status"] == "accepted"

        ti = await store.fetch_one(
            "SELECT * FROM task_inputs WHERE id = ?",
            (result["task_input_id"],),
        )
        assert ti["kind"] == "feedback"

    @pytest.mark.asyncio
    async def test_cross_project_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        await _insert_task(
            store, "task-other", project="other",
            status="running",
        )
        meta = _make_metadata(task_id="task-other")

        with pytest.raises(TaskProjectMismatch):
            await service.submit_capture(meta, _TEST_PNG)

    @pytest.mark.asyncio
    async def test_terminal_task_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        await _insert_task(store, "task-done", status="done")
        meta = _make_metadata(task_id="task-done")

        with pytest.raises(TaskNotFeedbackable, match="not eligible"):
            await service.submit_capture(meta, _TEST_PNG)

    @pytest.mark.asyncio
    async def test_failed_task_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        await _insert_task(store, "task-fail", status="failed")
        meta = _make_metadata(task_id="task-fail")

        with pytest.raises(TaskNotFeedbackable, match="not eligible"):
            await service.submit_capture(meta, _TEST_PNG)

    @pytest.mark.asyncio
    async def test_cancelled_task_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        await _insert_task(
            store, "task-cancel", status="cancelled"
        )
        meta = _make_metadata(task_id="task-cancel")

        with pytest.raises(TaskNotFeedbackable, match="not eligible"):
            await service.submit_capture(meta, _TEST_PNG)

    @pytest.mark.asyncio
    async def test_integrating_task_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        await _insert_task(
            store, "task-integ", status="integrating"
        )
        meta = _make_metadata(task_id="task-integ")

        with pytest.raises(TaskNotFeedbackable, match="not eligible"):
            await service.submit_capture(meta, _TEST_PNG)

    @pytest.mark.asyncio
    async def test_nonexistent_task_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        meta = _make_metadata(task_id="task-does-not-exist")

        with pytest.raises(TaskNotFeedbackable, match="not found"):
            await service.submit_capture(meta, _TEST_PNG)

    @pytest.mark.asyncio
    async def test_feedback_events(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        await _insert_task(store, "task-ev", status="running")
        meta = _make_metadata(task_id="task-ev")
        result = await service.submit_capture(meta, _TEST_PNG)

        events = await store.fetch_all(
            "SELECT * FROM events WHERE task_id = ? ORDER BY id",
            (result["task_id"],),
        )
        types = [e["type"] for e in events]
        assert "eagle_capture_accepted" in types
        assert "task_feedback_received" in types


# --- Idempotency ---

class TestIdempotency:
    @pytest.mark.asyncio
    async def test_identical_replay(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        request_id = _canonical_uuid()
        meta = _make_metadata(request_id=request_id)

        r1 = await service.submit_capture(meta, _TEST_PNG)
        assert r1["replayed"] is False

        r2 = await service.submit_capture(meta, _TEST_PNG)
        assert r2["replayed"] is True
        assert r2["submission_id"] == r1["submission_id"]
        assert r2["task_id"] == r1["task_id"]

    @pytest.mark.asyncio
    async def test_different_hash_conflict(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        request_id = _canonical_uuid()
        meta1 = _make_metadata(
            request_id=request_id, feedback_text="text A"
        )
        await service.submit_capture(meta1, _TEST_PNG)

        meta2 = _make_metadata(
            request_id=request_id, feedback_text="text B"
        )
        with pytest.raises(IdempotencyConflict):
            await service.submit_capture(meta2, _TEST_PNG)


# --- Submission status ---

class TestSubmissionStatus:
    @pytest.mark.asyncio
    async def test_get_status(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store)
        meta = _make_metadata()
        result = await service.submit_capture(meta, _TEST_PNG)

        status = await service.get_submission_status(
            result["submission_id"]
        )
        assert status is not None
        assert status["submission_id"] == result["submission_id"]
        assert status["task_id"] == result["task_id"]
        assert status["status"] == "accepted"
        assert status["task_status"] == "queued"
        assert status["input_status"] == "pending"

    @pytest.mark.asyncio
    async def test_get_nonexistent(
        self, service: EagleIngressService
    ) -> None:
        result = await service.get_submission_status("nonexistent")
        assert result is None


# --- Mapping revalidation on submission ---

class TestMappingRevalidation:
    @pytest.mark.asyncio
    async def test_deleted_mapping_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        mapping = await service.create_mapping(
            "https://example.com/app", "/app", "myproj"
        )
        await service.delete_mapping(mapping.id)
        meta = _make_metadata(mapping_id=mapping.id)

        with pytest.raises(PageUnregistered):
            await service.submit_capture(meta, _TEST_PNG)

    @pytest.mark.asyncio
    async def test_wrong_mapping_id_rejected(
        self, service: EagleIngressService, store: Store
    ) -> None:
        await _insert_mapping(store, mapping_id="map-real0001")
        meta = _make_metadata(mapping_id="map-wrong001")

        with pytest.raises(PageUnregistered):
            await service.submit_capture(meta, _TEST_PNG)


# --- Finalize ordering: staging not called before commit ---

class TestFinalizeOrdering:
    @pytest.mark.asyncio
    async def test_staging_not_called_on_validation_failure(
        self, store: Store, bus: EventBus
    ) -> None:
        """Staging must not happen if pre-transaction checks fail."""
        mock_storage = _mock_storage()
        svc = EagleIngressService(
            store, bus, mock_storage, _PROJECTS
        )
        # No mapping in DB -> PageUnregistered before staging
        meta = _make_metadata()
        with pytest.raises(PageUnregistered):
            await svc.submit_capture(meta, _TEST_PNG)

        mock_storage.stage_screenshot.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_finalize_called_after_db_commit(
        self, store: Store, bus: EventBus
    ) -> None:
        """Finalize happens after the DB transaction commits."""
        mock_storage = _mock_storage()
        svc = EagleIngressService(
            store, bus, mock_storage, _PROJECTS
        )
        await _insert_mapping(store)
        meta = _make_metadata()
        result = await svc.submit_capture(meta, _TEST_PNG)

        # DB rows exist (committed before finalize)
        sub = await store.fetch_one(
            "SELECT * FROM eagle_submissions WHERE id = ?",
            (result["submission_id"],),
        )
        assert sub is not None

        # Finalize was called
        mock_storage.finalize.assert_awaited_once()


# --- Publish failure does not affect return value ---

class TestPublishFailure:
    @pytest.mark.asyncio
    async def test_publish_failure_still_returns_result(
        self, store: Store
    ) -> None:
        """If bus.publish() raises, submission still succeeds."""
        mock_storage = _mock_storage()
        mock_bus = MagicMock(spec=EventBus)
        mock_bus.record = AsyncMock()
        mock_bus.publish = AsyncMock(
            side_effect=RuntimeError("publish failed")
        )
        svc = EagleIngressService(
            store, mock_bus, mock_storage, _PROJECTS
        )
        await _insert_mapping(store)
        meta = _make_metadata()

        result = await svc.submit_capture(meta, _TEST_PNG)

        assert result["status"] == "accepted"
        assert result["replayed"] is False
        mock_bus.publish.assert_awaited()


# --- Canonical hash ---

class TestCanonicalHash:
    def test_deterministic(self) -> None:
        meta = {"z": 1, "a": 2}
        json_str = canonical_metadata_json(meta)
        sha = compute_screenshot_sha256(b"data")
        h1 = compute_payload_sha256(json_str, sha)
        h2 = compute_payload_sha256(json_str, sha)
        assert h1 == h2

    def test_different_for_different_input(self) -> None:
        j1 = canonical_metadata_json({"a": 1})
        j2 = canonical_metadata_json({"a": 2})
        sha = "abc123"
        assert compute_payload_sha256(j1, sha) != (
            compute_payload_sha256(j2, sha)
        )


# --- Eligible status coverage ---

class TestEligibleStatuses:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status",
        ["queued", "planning", "running", "reviewing", "waiting"],
    )
    async def test_feedback_to_eligible_status(
        self, status: str,
        service: EagleIngressService, store: Store,
    ) -> None:
        await _insert_mapping(store)
        tid = f"task-{status}"
        await _insert_task(store, tid, status=status)
        meta = _make_metadata(
            task_id=tid, request_id=_canonical_uuid()
        )

        result = await service.submit_capture(meta, _TEST_PNG)
        assert result["route"] == "task_feedback"
        assert result["status"] == "accepted"
