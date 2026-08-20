from __future__ import annotations

from collections.abc import Sequence

from master.eagle.models import PageMapping


def match_mapping(url_path: str, mappings: Sequence[PageMapping]) -> PageMapping | None:
    """Return the active mapping with the longest path_prefix matching url_path."""
    best: PageMapping | None = None
    for mapping in mappings:
        if mapping.deleted_at is not None:
            continue
        if not _prefix_matches(mapping.path_prefix, url_path):
            continue
        if best is None or len(mapping.path_prefix) > len(best.path_prefix):
            best = mapping
    return best


def _prefix_matches(prefix: str, path: str) -> bool:
    if prefix == "/":
        return True
    if not path.startswith(prefix):
        return False
    remainder = path[len(prefix) :]
    return remainder == "" or remainder.startswith("/")
