from __future__ import annotations

import dataclasses

import pytest

from master.eagle.errors import (
    EagleError,
    IdempotencyConflict,
    InvalidCapture,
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
    NormalizedURL,
    PageMapping,
    Point,
    Rect,
    Submission,
    TaskInput,
    Viewport,
)


def test_page_mapping_instantiation_and_immutability() -> None:
    mapping = PageMapping(
        id="map-1",
        origin="https://example.com",
        path_prefix="/app",
        project="podium",
        created_at="2026-08-17T12:00:00Z",
        updated_at="2026-08-17T12:00:00Z",
    )
    assert mapping.deleted_at is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        mapping.project = "other"  # type: ignore[misc]


def test_rect_point_viewport_instantiation() -> None:
    rect = Rect(x=1.0, y=2.0, width=3.0, height=4.0)
    point = Point(x=5.0, y=6.0)
    viewport = Viewport(
        css_width=1440,
        css_height=900,
        device_pixel_ratio=2.0,
        browser_zoom=1.0,
        scroll_x=0.0,
        scroll_y=400.0,
    )
    assert (rect.x, rect.y, rect.width, rect.height) == (1.0, 2.0, 3.0, 4.0)
    assert (point.x, point.y) == (5.0, 6.0)
    assert viewport.css_width == 1440
    with pytest.raises(dataclasses.FrozenInstanceError):
        rect.x = 10.0  # type: ignore[misc]


def test_element_descriptor_and_capture_metadata_instantiation() -> None:
    target = ElementDescriptor(
        tag="button",
        role="button",
        accessible_name="Save",
        text="Save",
        selector_chain=("main > form > button.primary",),
        rect=Rect(x=1100, y=780, width=120, height=40),
        pointer=Point(x=1160, y=800),
    )
    metadata = CaptureMetadata(
        schema_version=1,
        request_id="0d4357ca-465f-43a3-8988-4a0f65e4c49b",
        mapping_id="map-b3f13d44",
        url="https://example.test/app/settings?tab=account",
        page_title="Settings",
        captured_at="2026-08-17T12:00:00Z",
        feedback_source="voice",
        feedback_text="Move this action into the header",
        task_id=None,
        viewport=Viewport(1440, 900, 2.0, 1.0, 0.0, 400.0),
        target=target,
        annotations=(),
    )
    assert metadata.target.tag == "button"
    assert metadata.annotations == ()
    with pytest.raises(dataclasses.FrozenInstanceError):
        metadata.task_id = "task-1"  # type: ignore[misc]


def test_submission_defaults() -> None:
    submission = Submission(
        id="sub-1",
        payload_sha256="a" * 64,
        project="podium",
        task_id="task-1",
        task_input_id="input-1",
        route="new_task",
        mapping_id="map-1",
        source_url="https://example.com/app",
        page_title="App",
        artifact_dir="/data/eagle/sub-1",
        screenshot_sha256="b" * 64,
        screenshot_bytes=1024,
        status="accepted",
    )
    assert submission.error is None
    assert submission.artifact_expires_at is None
    assert submission.created_at == ""


def test_task_input_defaults() -> None:
    task_input = TaskInput(
        id="input-1",
        task_id="task-1",
        kind="initial",
        source="eagle",
        text="Fix this",
        data="{}",
        status="pending",
        delivery_id="delivery-1",
    )
    assert task_input.delivery_attempts == 0
    assert task_input.last_attempt_at is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        task_input.status = "applied"  # type: ignore[misc]


def test_normalized_url_instantiation() -> None:
    normalized = NormalizedURL(
        origin="https://example.com", path="/app", raw_url="https://example.com/app"
    )
    assert normalized.origin == "https://example.com"
    assert normalized.path == "/app"


@pytest.mark.parametrize(
    ("error_cls", "expected_code", "expected_retryable"),
    [
        (PageUnregistered, "page_unregistered", False),
        (MappingProjectMissing, "mapping_project_missing", False),
        (TaskNotFeedbackable, "task_not_feedbackable", False),
        (TaskProjectMismatch, "task_project_mismatch", False),
        (IdempotencyConflict, "idempotency_conflict", False),
        (WrongInstance, "wrong_instance", True),
        (InvalidCapture, "invalid_capture", False),
    ],
)
def test_error_codes_and_retryable_flags(
    error_cls: type[EagleError], expected_code: str, expected_retryable: bool
) -> None:
    error = error_cls("something went wrong")
    assert isinstance(error, EagleError)
    assert error.code == expected_code
    assert error.retryable is expected_retryable
    assert error.message == "something went wrong"
    assert str(error) == "something went wrong"


def test_unsupported_url_error_carries_reason() -> None:
    error = UnsupportedURL("unsupported_scheme", "Unsupported URL scheme: 'ftp'")
    assert error.code == "unsupported_url"
    assert error.reason == "unsupported_scheme"
    assert error.retryable is False


def test_unsupported_url_error_defaults_message_to_reason() -> None:
    error = UnsupportedURL("invalid_host")
    assert error.message == "invalid_host"
