"""Eagle adapter configuration."""

from __future__ import annotations

from dataclasses import dataclass

EAGLE_DEFAULT_PORT = 8765
EAGLE_DEFAULT_MAX_REQUEST_BYTES = 16_777_216  # 16 MiB
EAGLE_DEFAULT_MAX_SCREENSHOT_BYTES = 12_582_912  # 12 MiB
EAGLE_DEFAULT_MAX_METADATA_BYTES = 262_144  # 256 KiB
EAGLE_DEFAULT_ARTIFACT_RETENTION_DAYS = 30
EAGLE_BIND_HOST = "127.0.0.1"


@dataclass(frozen=True, slots=True)
class EagleConfig:
    enabled: bool = False
    port: int = EAGLE_DEFAULT_PORT
    allowed_extension_ids: tuple[str, ...] = ()
    max_request_bytes: int = EAGLE_DEFAULT_MAX_REQUEST_BYTES
    artifact_retention_days: int = EAGLE_DEFAULT_ARTIFACT_RETENTION_DAYS
