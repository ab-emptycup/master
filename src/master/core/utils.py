"""Shared utilities."""
from __future__ import annotations
from master.core.entities import WorkerBrief


def partition_by_conflict(
    briefs: list[WorkerBrief],
) -> tuple[list[WorkerBrief], list[WorkerBrief]]:
    """Split briefs into parallel (no file overlap) and serial (conflicts)."""
    seen_files: set[str] = set()
    parallel: list[WorkerBrief] = []
    serial: list[WorkerBrief] = []

    for brief in briefs:
        files = set(brief.files)
        if files & seen_files:
            serial.append(brief)
        else:
            parallel.append(brief)
            seen_files |= files

    return parallel, serial
