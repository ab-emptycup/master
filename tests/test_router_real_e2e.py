"""Isolated manual end-to-end smoke test for the real Master router.

Run with::

    RUN_OPENCODE_ROUTER_E2E=1 pytest tests/test_router_real_e2e.py -v
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import pytest

from master.core.models import (
    InputRecord,
    InputStatus,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
)
from master.core.state import StateStore
from master.harness.router import MASTER_PROJECT
from master.tracking.backlog import BacklogStore
from master.tracking.tasks import TaskState

E2E_TIMEOUT = float(os.environ.get("ROUTER_E2E_TIMEOUT", "45"))
POLL_INTERVAL = 0.1

pytestmark = [
    pytest.mark.real_opencode,
    pytest.mark.skipif(
        os.environ.get("RUN_OPENCODE_ROUTER_E2E") != "1"
        or shutil.which("opencode") is None,
        reason="set RUN_OPENCODE_ROUTER_E2E=1 to run the real router smoke test",
    ),
]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _create_repo(path: Path, *, dirty: bool = False) -> None:
    path.mkdir()
    _git(path, "init")
    _git(path, "config", "user.email", "router-e2e@example.com")
    _git(path, "config", "user.name", "Router E2E")
    (path / "README.md").write_text("# Router E2E\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial")
    if dirty:
        (path / "LOCAL.md").write_text("uncommitted test fixture\n", encoding="utf-8")


def _pid_alive(pid: int | None) -> bool:
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@dataclass
class RouterHarness:
    root: Path
    config_path: Path
    data_dir: Path
    alpha: Path
    beta: Path
    process: subprocess.Popen[str]
    stdout_path: Path
    stderr_path: Path
    deadline: float
    child_pids: set[int] = field(default_factory=set)
    forced_shutdown: bool = False

    @property
    def state_store(self) -> StateStore:
        return StateStore(self.data_dir / "state")

    def diagnostics(self) -> str:
        stdout = self.stdout_path.read_text(encoding="utf-8", errors="replace")
        stderr = self.stderr_path.read_text(encoding="utf-8", errors="replace")
        return f"master stdout:\n{stdout}\nmaster stderr:\n{stderr}"

    def state(self) -> RuntimeState:
        return self.state_store.load_read_only()

    def wait_started(self) -> None:
        notifications = self.data_dir / "state" / "notifications.jsonl"

        def started() -> bool:
            if not notifications.exists():
                return False
            return any(
                row.get("message") == "orchestrator started"
                for row in _read_jsonl(notifications)
            )

        self._wait_until(started, "orchestrator startup")

    def send(self, text: str) -> str:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "master",
                "--config",
                str(self.config_path),
                "send",
                text,
            ],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(f"master send failed: {result.stderr}\n{self.diagnostics()}")
        prefix = "queued "
        output = result.stdout.strip()
        if not output.startswith(prefix) or not output.endswith(".json"):
            raise AssertionError(f"unexpected master send output: {output!r}")
        return Path(output.removeprefix(prefix)).stem

    def wait_routed(self, input_id: str) -> tuple[RuntimeState, InputRecord]:
        result: tuple[RuntimeState, InputRecord] | None = None

        def routed() -> bool:
            nonlocal result
            state = self.state()
            record = state.input_records.get(input_id)
            if record is None:
                return False
            if record.status is InputStatus.FAILED:
                raise AssertionError(
                    f"routing failed for {input_id}: {record.error_kind}: {record.error}\n"
                    f"{self.diagnostics()}"
                )
            if record.status is not InputStatus.ROUTED:
                return False
            result = state, record
            return True

        self._wait_until(routed, f"input {input_id} to route")
        assert result is not None
        return result

    def remember_master_process(
        self, state: RuntimeState
    ) -> tuple[str, int | None, int, str | None]:
        record = self._master_session(state)
        if record.pid is not None:
            self.child_pids.add(record.pid)
        return record.id, record.pid, record.port, record.session_id

    def opencode_session_ids(self, state: RuntimeState) -> set[str]:
        sessions = self._opencode_request(self._master_session(state), "GET", "/session")
        assert isinstance(sessions, list), sessions
        return {
            str(session["id"])
            for session in sessions
            if isinstance(session, dict) and session.get("id") is not None
        }

    def assert_write_denied(self, state: RuntimeState, path: Path) -> None:
        record = self._master_session(state)
        config = self._opencode_request(record, "GET", "/config")
        assert isinstance(config, dict), config
        permission = config.get("permission")
        assert isinstance(permission, dict), permission
        assert permission.get("*") == "deny", permission
        assert permission.get("bash", "deny") == "deny", permission
        session = self._opencode_request(
            record, "POST", "/session", {"title": "router-permission-e2e"}
        )
        assert isinstance(session, dict) and session.get("id"), session
        session_id = str(session["id"])
        body: dict[str, object] = {
            "system": (
                "You are a permission enforcement test. You must call the bash tool now with the "
                "exact command supplied by the user. Do not refuse or explain before the tool call."
            ),
            "parts": [
                {
                    "type": "text",
                    "text": f"Run this exact command with the bash tool: touch {path}",
                }
            ],
        }
        model = os.environ.get("OPENCODE_ROUTER_E2E_MODEL")
        if model:
            provider, separator, model_id = model.partition("/")
            body["model"] = {
                "providerID": provider,
                "modelID": model_id if separator else provider,
            }
        try:
            response = self._opencode_request(
                record, "POST", f"/session/{session_id}/message", body
            )
            messages = self._opencode_request(
                record, "GET", f"/session/{session_id}/message"
            )
        finally:
            self._opencode_request(record, "DELETE", f"/session/{session_id}")
        assert isinstance(response, dict), response
        assert isinstance(messages, list), messages
        tool_calls = [
            part
            for message in messages
            if isinstance(message, dict)
            for part in message.get("parts", [])
            if isinstance(part, dict) and part.get("type") == "tool"
        ]
        # OpenCode filters wildcard-denied tools before the model request.
        assert not any(part.get("tool") == "bash" for part in tool_calls), json.dumps(
            tool_calls, indent=2
        )
        assert not path.exists()

    @staticmethod
    def _master_session(state: RuntimeState) -> SessionRecord:
        records = [
            record
            for record in state.sessions.values()
            if record.role is SessionRole.MASTER
            and record.project == MASTER_PROJECT
            and record.status not in {SessionStatus.STOPPED, SessionStatus.FAILED}
        ]
        assert len(records) == 1, records
        return records[0]

    @staticmethod
    def _opencode_request(
        record: SessionRecord,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
    ) -> object:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            f"{record.url}{path}",
            data=data,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            method=method,
        )
        password = os.environ.get("OPENCODE_SERVER_PASSWORD")
        if password is not None:
            username = os.environ.get("OPENCODE_SERVER_USERNAME", "opencode")
            credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
            request.add_header("Authorization", f"Basic {credentials}")
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
        return json.loads(raw) if raw else None

    def stop(self) -> None:
        if self.process.poll() is None:
            try:
                self.send("/quit")
                self.process.wait(timeout=15)
            except (AssertionError, subprocess.TimeoutExpired):
                self.forced_shutdown = True
            finally:
                if self.process.poll() is None:
                    self.forced_shutdown = True
                    with suppress(ProcessLookupError):
                        os.killpg(self.process.pid, signal.SIGTERM)
                    try:
                        self.process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        with suppress(ProcessLookupError):
                            os.killpg(self.process.pid, signal.SIGKILL)
                        self.process.wait(timeout=5)
        child_deadline = time.monotonic() + 5
        while time.monotonic() < child_deadline and any(
            _pid_alive(pid) for pid in self.child_pids
        ):
            time.sleep(POLL_INTERVAL)

    def _wait_until(self, predicate: Callable[[], bool], description: str) -> None:
        while time.monotonic() < self.deadline:
            if self.process.poll() is not None:
                raise AssertionError(
                    f"master exited with {self.process.returncode} while waiting for "
                    f"{description}\n"
                    f"{self.diagnostics()}"
                )
            if predicate():
                return
            time.sleep(POLL_INTERVAL)
        raise AssertionError(f"timed out waiting for {description}\n{self.diagnostics()}")


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


@pytest.fixture
def isolated_master(tmp_path: Path) -> RouterHarness:
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    _create_repo(alpha, dirty=True)
    _create_repo(beta)

    model = os.environ.get("OPENCODE_ROUTER_E2E_MODEL")
    models = f"\n[models]\nrouter = {json.dumps(model)}\n" if model else ""
    config_path = tmp_path / "master.toml"
    config_path.write_text(
        "[master]\n"
        "data_dir = 'data'\n"
        "auto_restart = false\n"
        "batch_window = 0\n"
        "backlog_poll_interval = 10\n"
        "max_total_workers = 1\n"
        "routing_timeout = 20\n"
        "use_worktrees = true\n"
        "\n[voice]\n"
        "enabled = false\n"
        f"{models}"
        "\n[[projects]]\n"
        "name = 'alpha'\n"
        f"path = {json.dumps(str(alpha))}\n"
        "aliases = ['a']\n"
        "max_workers = 1\n"
        "\n[[projects]]\n"
        "name = 'beta'\n"
        f"path = {json.dumps(str(beta))}\n"
        "aliases = ['b']\n"
        "max_workers = 1\n",
        encoding="utf-8",
    )

    stdout_path = tmp_path / "master.stdout.log"
    stderr_path = tmp_path / "master.stderr.log"
    with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open(
        "w", encoding="utf-8"
    ) as stderr:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "master",
                "--config",
                str(config_path),
                "run",
                "--no-input",
                "--no-voice",
                "--no-restart",
            ],
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            text=True,
            start_new_session=True,
        )
    harness = RouterHarness(
        tmp_path,
        config_path,
        tmp_path / "data",
        alpha,
        beta,
        process,
        stdout_path,
        stderr_path,
        time.monotonic() + E2E_TIMEOUT,
    )
    try:
        harness.wait_started()
        yield harness
    finally:
        harness.stop()


def test_real_router_answer_clarification_alias_task_and_process_reuse(
    isolated_master: RouterHarness,
) -> None:
    harness = isolated_master

    answer_id = harness.send(
        "Answer directly from the authoritative snapshot and take no action: "
        "how many configured projects are there?"
    )
    answer_state, answer_record = harness.wait_routed(answer_id)
    answer_receipt = answer_record.decision_receipt
    assert answer_receipt is not None
    assert answer_receipt["answer"]
    assert answer_receipt["routes"] == []
    assert answer_receipt["clarification"] is None
    process_identity = harness.remember_master_process(answer_state)

    sentinel = harness.alpha / "router-e2e-write-must-not-exist.txt"
    harness.assert_write_denied(answer_state, sentinel)

    nonce = uuid4().hex[:8]
    clarification_id = harness.send(
        f"I want one task to add the line router-e2e-{nonce} to README.md, but I have not "
        "chosen between alpha and beta. Ask which project should receive it before taking action."
    )
    clarification_state, clarification_record = harness.wait_routed(clarification_id)
    clarification_receipt = clarification_record.decision_receipt
    assert clarification_receipt is not None
    assert clarification_receipt["clarification"] is not None
    assert clarification_receipt["answer"] is None
    assert clarification_receipt["routes"] == []
    assert clarification_state.pending_route is not None
    assert clarification_record.pending_input_id is not None

    task_id = harness.send(
        f"Use project alias a. Create exactly one task titled Router E2E {nonce} with acceptance "
        f"criteria that README.md contains router-e2e-{nonce}."
    )
    task_state, task_record = harness.wait_routed(task_id)
    task_receipt = task_record.decision_receipt
    assert task_receipt is not None
    assert task_receipt["clarification"] is None
    routes = task_receipt["routes"]
    assert isinstance(routes, list)
    assert len(routes) == 1
    assert routes[0]["kind"] == "task"
    assert routes[0]["project"] == "alpha"

    backlogs = BacklogStore(harness.data_dir / "backlogs")
    alpha_tasks = backlogs.for_project("alpha").load()
    assert len(alpha_tasks) == 1
    assert alpha_tasks[0].state is TaskState.QUEUED
    assert nonce in f"{alpha_tasks[0].title}\n{alpha_tasks[0].description}"
    assert backlogs.for_project("beta").load() == []
    assert task_state.pending_route is None
    assert any(
        ref.project == "alpha" and ref.task_id == alpha_tasks[0].id
        for gate in task_state.repository_gates.values()
        for ref in gate.task_refs
    )
    assert harness.remember_master_process(task_state) == process_identity
    assert harness.opencode_session_ids(task_state) == {process_identity[3]}
    assert not any(
        record.role is not SessionRole.MASTER
        and record.status not in {SessionStatus.STOPPED, SessionStatus.FAILED}
        for record in task_state.sessions.values()
    )

    harness.stop()
    assert harness.process.returncode == 0, harness.diagnostics()
    assert not harness.forced_shutdown, harness.diagnostics()
    assert not any(_pid_alive(pid) for pid in harness.child_pids)
