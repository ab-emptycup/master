"""Startup reconciliation for Eagle artifacts."""

from __future__ import annotations

import logging
import shutil

from master.db.store import Store
from master.eagle.storage import ArtifactStorage

logger = logging.getLogger(__name__)


async def reconcile_artifacts(store: Store, storage: ArtifactStorage) -> None:
    staging = storage.staging_dir()
    if staging.exists():
        for entry in staging.iterdir():
            if entry.name.startswith(".") and entry.is_dir():
                logger.info("removing orphan staging dir: %s", entry.name)
                shutil.rmtree(entry, ignore_errors=True)

    submissions = storage.submissions_dir()
    if not submissions.exists():
        return

    for entry in submissions.iterdir():
        if not entry.is_dir():
            continue
        submission_id = entry.name
        row = await store.fetch_one(
            "SELECT id FROM eagle_captures WHERE id = ? "
            "UNION SELECT id FROM eagle_submissions WHERE id = ?",
            (submission_id, submission_id),
        )
        if row is None:
            logger.info("removing orphan submission dir: %s", submission_id)
            shutil.rmtree(entry, ignore_errors=True)
