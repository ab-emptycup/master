from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Rect:
    x: float
    y: float
    width: float
    height: float


@dataclass(frozen=True, slots=True)
class Point:
    x: float
    y: float


@dataclass(frozen=True, slots=True)
class Viewport:
    css_width: int
    css_height: int
    device_pixel_ratio: float
    browser_zoom: float
    scroll_x: float
    scroll_y: float


@dataclass(frozen=True, slots=True)
class ElementDescriptor:
    tag: str
    role: str | None
    accessible_name: str | None
    text: str | None
    selector_chain: tuple[str, ...]
    rect: Rect
    pointer: Point


@dataclass(frozen=True, slots=True)
class CaptureMetadata:
    schema_version: int
    request_id: str
    mapping_id: str
    url: str
    page_title: str
    captured_at: str
    feedback_source: str
    feedback_text: str
    task_id: str | None
    viewport: Viewport
    target: ElementDescriptor
    annotations: tuple[dict, ...]  # opaque annotation records


@dataclass(frozen=True, slots=True)
class PageMapping:
    id: str
    origin: str
    path_prefix: str
    project: str
    created_at: str
    updated_at: str
    deleted_at: str | None = None


@dataclass(frozen=True, slots=True)
class Submission:
    id: str
    payload_sha256: str
    project: str
    task_id: str
    task_input_id: str
    route: str  # "new_task" or "task_feedback"
    mapping_id: str
    source_url: str
    page_title: str
    artifact_dir: str
    screenshot_sha256: str
    screenshot_bytes: int
    status: str  # "accepted", "applied", "failed"
    artifact_expires_at: str | None = None
    error: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class TaskInput:
    id: str
    task_id: str
    kind: str  # "initial" or "feedback"
    source: str
    text: str
    data: str  # JSON string
    status: str  # "pending", "delivering", "applied", "failed"
    delivery_id: str
    delivery_attempts: int = 0
    last_attempt_at: str | None = None
    application: str | None = None
    error: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class NormalizedURL:
    origin: str  # scheme + canonical host + non-default port
    path: str  # normalized path
    raw_url: str  # original URL for display
