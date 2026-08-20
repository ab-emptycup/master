"""Artifact storage for Eagle submissions."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger(__name__)


class ArtifactStorage:
    def __init__(self, data_dir: Path) -> None:
        self._base = data_dir / "eagle"

    @property
    def base_dir(self) -> Path:
        return self._base

    async def ensure_dirs(self) -> None:
        for d in (self._base, self._base / "submissions", self._base / "staging"):
            d.mkdir(parents=True, exist_ok=True)

    async def stage_screenshot(self, submission_id: str, png_data: bytes) -> Path:
        nonce = uuid4().hex[:8]
        staging = self._base / "staging" / f".{submission_id}-{nonce}"
        staging.mkdir(parents=True, exist_ok=True)
        target = staging / "capture.png"
        target.write_bytes(png_data)
        return staging

    async def finalize(
        self, submission_id: str, staging_path: Path, metadata: dict
    ) -> Path:
        final_dir = self._base / "submissions" / submission_id
        os.rename(str(staging_path), str(final_dir))

        meta_path = final_dir / "capture.json"
        meta_path.write_text(json.dumps(metadata, sort_keys=True))

        return Path("submissions") / submission_id

    async def remove_staging(self, staging_path: Path) -> None:
        if staging_path.exists():
            shutil.rmtree(staging_path, ignore_errors=True)

    async def remove_submission(self, submission_id: str) -> None:
        d = self._base / "submissions" / submission_id
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)

    def submission_dir(self, submission_id: str) -> Path:
        return self._base / "submissions" / submission_id

    def staging_dir(self) -> Path:
        return self._base / "staging"

    def submissions_dir(self) -> Path:
        return self._base / "submissions"


def compute_screenshot_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_payload_sha256(metadata_json: str, screenshot_hex: str) -> str:
    payload = metadata_json.encode("utf-8") + b"\x00" + screenshot_hex.lower().encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def canonical_metadata_json(metadata: dict) -> str:
    return json.dumps(metadata, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
