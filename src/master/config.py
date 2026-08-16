from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class VoiceConfig:
    enabled: bool = False
    command: tuple[str, ...] = ("whisper-stream",)
    silence_seconds: float = 3.0
    vad_threshold: float = 0.6
