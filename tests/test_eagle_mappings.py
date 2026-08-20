from __future__ import annotations

from master.eagle.mappings import match_mapping
from master.eagle.models import PageMapping


def _mapping(
    path_prefix: str, *, mapping_id: str = "map", deleted_at: str | None = None
) -> PageMapping:
    return PageMapping(
        id=mapping_id,
        origin="https://example.com",
        path_prefix=path_prefix,
        project="podium",
        created_at="2026-08-17T12:00:00Z",
        updated_at="2026-08-17T12:00:00Z",
        deleted_at=deleted_at,
    )


def test_exact_prefix_match() -> None:
    mapping = _mapping("/app")
    assert match_mapping("/app", [mapping]) is mapping


def test_longest_prefix_wins() -> None:
    short = _mapping("/app", mapping_id="short")
    long = _mapping("/app/settings", mapping_id="long")
    assert match_mapping("/app/settings/general", [short, long]) is long
    assert match_mapping("/app/settings/general", [long, short]) is long


def test_segment_boundary_app_matches_app_settings() -> None:
    mapping = _mapping("/app")
    assert match_mapping("/app/settings", [mapping]) is mapping


def test_segment_boundary_app_does_not_match_application() -> None:
    mapping = _mapping("/app")
    assert match_mapping("/application", [mapping]) is None


def test_root_matches_everything() -> None:
    root = _mapping("/")
    assert match_mapping("/anything/at/all", [root]) is root
    assert match_mapping("/", [root]) is root


def test_root_loses_to_more_specific_match() -> None:
    root = _mapping("/", mapping_id="root")
    specific = _mapping("/app", mapping_id="specific")
    assert match_mapping("/app/settings", [root, specific]) is specific


def test_deleted_mappings_excluded() -> None:
    deleted = _mapping("/app", deleted_at="2026-08-17T12:00:00Z")
    assert match_mapping("/app", [deleted]) is None


def test_deleted_mapping_does_not_shadow_active_shorter_match() -> None:
    deleted = _mapping("/app/settings", mapping_id="deleted", deleted_at="2026-08-17T12:00:00Z")
    active = _mapping("/app", mapping_id="active")
    assert match_mapping("/app/settings", [deleted, active]) is active


def test_no_match_returns_none() -> None:
    mapping = _mapping("/app")
    assert match_mapping("/other", [mapping]) is None


def test_empty_mappings_returns_none() -> None:
    assert match_mapping("/app", []) is None
