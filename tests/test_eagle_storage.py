"""Tests for ArtifactStorage."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from master.eagle.storage import (
    ArtifactStorage,
    canonical_metadata_json,
    compute_payload_sha256,
    compute_screenshot_sha256,
)

# Minimal valid 1x1 PNG (67 bytes)
_MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n"  # signature
    b"\x00\x00\x00\rIHDR"  # IHDR chunk header
    b"\x00\x00\x00\x01"  # width=1
    b"\x00\x00\x00\x01"  # height=1
    b"\x08\x02"  # bit depth=8, color type=2 (RGB)
    b"\x00\x00\x00"  # compression, filter, interlace
    b"\x90wS\xde"  # CRC
    b"\x00\x00\x00\x0cIDATx"  # IDAT chunk
    b"\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05"
    b"\x18\xd8N"  # CRC
    b"\x00\x00\x00\x00IEND"  # IEND chunk
    b"\xaeB`\x82"  # CRC
)


@pytest.fixture
def storage(tmp_path: Path) -> ArtifactStorage:
    return ArtifactStorage(tmp_path)


@pytest.mark.asyncio
async def test_ensure_dirs(storage: ArtifactStorage, tmp_path: Path) -> None:
    await storage.ensure_dirs()
    assert (tmp_path / "eagle").is_dir()
    assert (tmp_path / "eagle" / "submissions").is_dir()
    assert (tmp_path / "eagle" / "staging").is_dir()


@pytest.mark.asyncio
async def test_stage_and_finalize(storage: ArtifactStorage, tmp_path: Path) -> None:
    await storage.ensure_dirs()
    sid = "test-sub-001"

    staging = await storage.stage_screenshot(sid, _MINIMAL_PNG)
    assert staging.exists()
    assert staging.name.startswith(f".{sid}-")
    assert (staging / "capture.png").read_bytes() == _MINIMAL_PNG

    meta = {"url": "https://example.com", "screenshot_sha256": "abc", "screenshot_bytes": len(_MINIMAL_PNG)}
    rel = await storage.finalize(sid, staging, meta)

    assert not staging.exists()
    assert rel == Path("submissions") / sid

    final = tmp_path / "eagle" / rel
    assert (final / "capture.png").read_bytes() == _MINIMAL_PNG
    saved_meta = json.loads((final / "capture.json").read_text())
    assert saved_meta["url"] == "https://example.com"


@pytest.mark.asyncio
async def test_remove_staging(storage: ArtifactStorage, tmp_path: Path) -> None:
    await storage.ensure_dirs()
    staging = await storage.stage_screenshot("rm-test", _MINIMAL_PNG)
    assert staging.exists()
    await storage.remove_staging(staging)
    assert not staging.exists()


@pytest.mark.asyncio
async def test_remove_staging_nonexistent(storage: ArtifactStorage) -> None:
    await storage.remove_staging(Path("/nonexistent/path"))


@pytest.mark.asyncio
async def test_remove_submission(storage: ArtifactStorage, tmp_path: Path) -> None:
    await storage.ensure_dirs()
    staging = await storage.stage_screenshot("del-sub", _MINIMAL_PNG)
    await storage.finalize("del-sub", staging, {"x": 1})
    assert storage.submission_dir("del-sub").exists()

    await storage.remove_submission("del-sub")
    assert not storage.submission_dir("del-sub").exists()


@pytest.mark.asyncio
async def test_submission_dir(storage: ArtifactStorage, tmp_path: Path) -> None:
    expected = tmp_path / "eagle" / "submissions" / "my-id"
    assert storage.submission_dir("my-id") == expected


@pytest.mark.asyncio
async def test_staging_dir_is_hidden(storage: ArtifactStorage, tmp_path: Path) -> None:
    await storage.ensure_dirs()
    staging = await storage.stage_screenshot("hidden-test", _MINIMAL_PNG)
    assert staging.name.startswith(".")


def test_compute_screenshot_sha256() -> None:
    sha = compute_screenshot_sha256(b"hello")
    assert len(sha) == 64
    assert sha == compute_screenshot_sha256(b"hello")
    assert sha != compute_screenshot_sha256(b"world")


def test_compute_payload_sha256() -> None:
    meta = '{"a":1}'
    ss_hex = "abcdef0123456789"
    h1 = compute_payload_sha256(meta, ss_hex)
    assert len(h1) == 64
    # deterministic
    assert h1 == compute_payload_sha256(meta, ss_hex)
    # different input -> different hash
    assert h1 != compute_payload_sha256('{"a":2}', ss_hex)


def test_canonical_metadata_json() -> None:
    d = {"b": 2, "a": 1}
    result = canonical_metadata_json(d)
    assert result == '{"a":1,"b":2}'
    # deterministic
    assert result == canonical_metadata_json({"a": 1, "b": 2})
