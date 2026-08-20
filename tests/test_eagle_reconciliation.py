"""Tests for Eagle artifact reconciliation."""

from __future__ import annotations

from pathlib import Path

import pytest

from master.db.schema import initialize
from master.db.store import Store
from master.eagle.reconciliation import reconcile_artifacts
from master.eagle.storage import ArtifactStorage


@pytest.fixture
async def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "test.db")
    await s.open()
    await initialize(s)
    yield s
    await s.close()


@pytest.fixture
def storage(tmp_path: Path) -> ArtifactStorage:
    return ArtifactStorage(tmp_path)


@pytest.mark.asyncio
async def test_orphan_staging_cleaned(store: Store, storage: ArtifactStorage) -> None:
    await storage.ensure_dirs()
    # Create orphan staging dirs
    staging_dir = storage.staging_dir()
    (staging_dir / ".orphan-abc-12345678").mkdir()
    (staging_dir / ".orphan-def-87654321").mkdir()

    await reconcile_artifacts(store, storage)

    entries = list(staging_dir.iterdir())
    assert len(entries) == 0


@pytest.mark.asyncio
async def test_orphan_submission_cleaned(store: Store, storage: ArtifactStorage) -> None:
    await storage.ensure_dirs()
    # Create a submission dir with no DB row
    submissions_dir = storage.submissions_dir()
    (submissions_dir / "orphan-sub-001").mkdir()

    await reconcile_artifacts(store, storage)

    assert not (submissions_dir / "orphan-sub-001").exists()


@pytest.mark.asyncio
async def test_valid_submission_preserved(store: Store, storage: ArtifactStorage, tmp_path: Path) -> None:
    await storage.ensure_dirs()
    submissions_dir = storage.submissions_dir()
    sub_id = "valid-sub-001"
    (submissions_dir / sub_id).mkdir()

    # Insert a matching DB row: need a task first, then task_input, then submission
    now = "2025-01-01T00:00:00+00:00"
    await store.execute(
        "INSERT INTO tasks (id, project, status, kind, summary, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("task-001", "myproj", "queued", "feature", "test", now, now),
    )
    await store.execute(
        "INSERT INTO task_inputs "
        "(id, task_id, kind, source, text, data, status, delivery_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("ti-001", "task-001", "initial", "eagle", "text", "{}", "pending", "del-001", now, now),
    )
    await store.execute(
        "INSERT INTO page_mappings (id, origin, path_prefix, project, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("map-001", "https://example.com", "/", "myproj", now, now),
    )
    await store.execute(
        "INSERT INTO eagle_submissions "
        "(id, payload_sha256, project, task_id, task_input_id, route, mapping_id, "
        "source_url, page_title, artifact_dir, screenshot_sha256, screenshot_bytes, "
        "status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (sub_id, "sha", "myproj", "task-001", "ti-001", "new_task", "map-001",
         "https://example.com/", "Title", f"submissions/{sub_id}", "sha", 100,
         "accepted", now, now),
    )

    await reconcile_artifacts(store, storage)

    assert (submissions_dir / sub_id).exists()


@pytest.mark.asyncio
async def test_reconcile_no_dirs(store: Store, storage: ArtifactStorage) -> None:
    """Reconciliation is a no-op if dirs don't exist yet."""
    await reconcile_artifacts(store, storage)


@pytest.mark.asyncio
async def test_non_hidden_staging_dirs_left_alone(store: Store, storage: ArtifactStorage) -> None:
    """Only dot-prefixed dirs in staging are cleaned."""
    await storage.ensure_dirs()
    staging_dir = storage.staging_dir()
    (staging_dir / "not-hidden").mkdir()

    await reconcile_artifacts(store, storage)

    assert (staging_dir / "not-hidden").exists()
