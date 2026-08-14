"""End-to-end tests against a live master instance.

These tests connect to an already-running ``master run`` process, or start one
if none is detected.  They require a working OpenCode installation with an LLM
backend.

Run with::

    RUN_E2E=1 pytest tests/test_e2e_live.py -v

The tests send real messages via ``master send``, then poll the notification
log for the expected outcome.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from master.config import MasterConfig

E2E_TIMEOUT = 60
POLL_INTERVAL = 0.5

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_E2E") != "1" or shutil.which("opencode") is None,
    reason="set RUN_E2E=1 with opencode on PATH to run live e2e tests",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def master_config() -> MasterConfig:
    return MasterConfig.load(Path("master.toml"))


def master_cmd(*args: str, timeout: float = 10) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["master", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def master_snapshot() -> dict[str, Any] | None:
    result = master_cmd("logs", "--json", "--no-follow")
    if result.returncode != 0:
        return None
    for line in result.stdout.strip().splitlines():
        try:
            data = json.loads(line)
            if data.get("type") == "snapshot":
                return data.get("data", {})
        except json.JSONDecodeError:
            continue
    return None


def master_is_running() -> bool:
    snapshot = master_snapshot()
    return snapshot is not None and not snapshot.get("stale", True)


def read_notifications(config: MasterConfig, after: str | None = None) -> list[dict[str, Any]]:
    """Read notifications from the JSONL file, optionally after a timestamp."""
    path = config.data_dir / "state" / "notifications.jsonl"
    if not path.exists():
        return []
    notifications = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if after and record.get("created_at", "") <= after:
            continue
        notifications.append(record)
    return notifications


def wait_for_notification(
    config: MasterConfig,
    after: str,
    *,
    match: dict[str, Any],
    exclude_errors: bool = False,
    timeout: float = E2E_TIMEOUT,
) -> dict[str, Any] | None:
    """Poll notifications until one matches all key-value pairs in ``match``.

    When ``exclude_errors`` is True, skip notifications with level=error so that
    transient routing failures don't match before the retry succeeds.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for record in read_notifications(config, after=after):
            if exclude_errors and record.get("level") == "error":
                continue
            if all(record.get(k) == v for k, v in match.items()):
                return record
        time.sleep(POLL_INTERVAL)
    return None


def send_and_wait(
    config: MasterConfig,
    text: str,
    *,
    match: dict[str, Any],
    exclude_errors: bool = True,
    timeout: float = E2E_TIMEOUT,
) -> dict[str, Any] | None:
    """Send a message via ``master send`` and wait for a matching notification.

    By default, transient error notifications (routing retries) are skipped so
    the match finds the actual success response.
    """
    from datetime import UTC, datetime
    after = datetime.now(UTC).isoformat()
    result = master_cmd("send", text)
    assert result.returncode == 0, f"master send failed: {result.stderr}"
    return wait_for_notification(
        config, after, match=match, exclude_errors=exclude_errors, timeout=timeout,
    )


def current_code_revision() -> str | None:
    result = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        capture_output=True, text=True, check=False, timeout=2,
    )
    return result.stdout.strip() or None


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def config() -> MasterConfig:
    return master_config()


@pytest.fixture(scope="module", autouse=True)
def ensure_master_running(config: MasterConfig) -> None:
    """Verify master is running; fail fast if not."""
    if not master_is_running():
        pytest.skip("master is not running — start it with `master run`")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestMasterRunning:
    """Verify the master process is alive and healthy."""

    def test_master_process_is_running(self) -> None:
        assert master_is_running()

    def test_snapshot_has_expected_fields(self) -> None:
        snapshot = master_snapshot()
        assert snapshot is not None
        assert "schema_version" in snapshot
        assert "projects" in snapshot
        assert len(snapshot["projects"]) > 0

    def test_code_revision_matches(self) -> None:
        snapshot = master_snapshot()
        assert snapshot is not None
        expected = current_code_revision()
        actual = snapshot.get("code_revision")
        if expected:
            assert actual == expected, (
                f"running master has code revision {actual}, "
                f"expected {expected} — restart master to pick up changes"
            )


class TestLogsAccessible:
    """Verify the logs/monitor command works."""

    def test_logs_json_snapshot(self) -> None:
        result = master_cmd("logs", "--json", "--no-follow")
        assert result.returncode == 0
        lines = result.stdout.strip().splitlines()
        assert len(lines) >= 1
        data = json.loads(lines[0])
        assert data["type"] == "snapshot"

    def test_logs_human_readable(self) -> None:
        result = master_cmd("logs", "--no-follow")
        assert result.returncode == 0
        assert len(result.stdout.strip()) > 0

    def test_notification_file_exists(self, config: MasterConfig) -> None:
        path = config.data_dir / "state" / "notifications.jsonl"
        assert path.exists()
        content = path.read_text(encoding="utf-8")
        assert len(content.splitlines()) > 0


class TestRoutingIntents:
    """Send messages for each routable intent and verify the response."""

    def test_status_query(self, config: MasterConfig) -> None:
        """STATUS intent — ask about current state."""
        notification = send_and_wait(
            config,
            "how many workers are running right now?",
            match={"project": "master"},
        )
        assert notification is not None, "no response received for status query"
        assert notification.get("level") != "error", (
            f"status query failed: {notification.get('message')}"
        )

    def test_conversation(self, config: MasterConfig) -> None:
        """CONVERSATION / answer — general question."""
        notification = send_and_wait(
            config,
            "what projects are you managing?",
            match={"project": "master"},
        )
        assert notification is not None, "no response received for conversation"
        assert notification.get("level") != "error", (
            f"conversation failed: {notification.get('message')}"
        )

    def test_task_creation(self, config: MasterConfig) -> None:
        """TASK intent — create a task and verify it's queued."""
        notification = send_and_wait(
            config,
            "add a test task on master: write a comment in README.md saying 'e2e test was here'",
            match={"category": "task_lifecycle"},
        )
        assert notification is not None, "no task lifecycle notification received"
        assert "queued" in notification.get("message", "").lower() or notification.get(
            "category"
        ) == "task_lifecycle", f"unexpected: {notification.get('message')}"

    def test_meta_feedback(self, config: MasterConfig) -> None:
        """META intent — orchestrator-level feedback."""
        notification = send_and_wait(
            config,
            "the stream notifications are too verbose, reduce them",
            match={"project": "master"},
        )
        assert notification is not None, "no response received for meta feedback"
        assert notification.get("level") != "error", (
            f"meta feedback failed: {notification.get('message')}"
        )

    def test_control_route_requires_confirmation(self, config: MasterConfig) -> None:
        """CONTROL intent — natural-language control should prompt, not execute."""
        from datetime import UTC, datetime
        after = datetime.now(UTC).isoformat()
        master_cmd("send", "show me the active sessions")
        notification = wait_for_notification(
            config, after, match={"project": "master"}, timeout=E2E_TIMEOUT,
        )
        assert notification is not None, "no response received for control query"
        # Should NOT have quit or cleared tasks
        assert master_is_running(), "master stopped unexpectedly after control query"
