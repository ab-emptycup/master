from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from master.__main__ import _replace_process
from master.config import MasterConfig
from master.core.loop import MasterApplication
from master.core.models import (
    PendingInputStatus,
    RestartStatus,
    RuntimeState,
    SessionRecord,
    SessionRole,
    SessionStatus,
)
from master.core.restart import SourceWatcher
from master.harness.acp import OpenCodeClient
from master.harness.repository import RepositoryCoordinator
from master.harness.router import MasterDecision, MasterIntent, MasterRoute
from master.harness.session import SessionHandle, SessionRegistry


def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "master.toml"
    path.write_text(
        "[master]\n"
        "data_dir = 'data'\n"
        "opencode_command = 'true'\n"
        "auto_restart = false\n"
        "[voice]\n"
        "enabled = false\n"
        "[[projects]]\n"
        "name = 'master'\n"
        f"path = '{tmp_path}'\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.asyncio
async def test_source_watcher_reports_sorted_added_removed_and_modified_paths(
    tmp_path: Path,
) -> None:
    source = tmp_path / "src"
    source.mkdir()
    modified = source / "z.py"
    removed = source / "m.py"
    modified.write_text("old\n", encoding="utf-8")
    removed.write_text("remove\n", encoding="utf-8")
    watcher = SourceWatcher(source, interval=0.001)
    changed: asyncio.Future[tuple[str, ...]] = asyncio.get_running_loop().create_future()

    async def receive(paths: tuple[str, ...]) -> None:
        if not changed.done():
            changed.set_result(paths)

    modified.write_text("new content\n", encoding="utf-8")
    removed.unlink()
    nested = source / "nested"
    nested.mkdir()
    (nested / "a.py").write_text("added\n", encoding="utf-8")
    task = asyncio.create_task(watcher.watch(receive))
    try:
        assert await asyncio.wait_for(changed, 1) == ("m.py", "nested/a.py", "z.py")
        assert watcher._baseline == watcher._snapshot()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_idle_source_change_persists_nonce_and_requests_controlled_replacement(
    tmp_path: Path,
) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))

    await app._source_changed(("core/restart.py",))

    request = app.state.restart_request
    assert request is not None
    assert request.status is RestartStatus.RESTARTING
    assert request.generation_nonce == app._replacement_nonce
    assert app.stop_event.is_set()


@pytest.mark.asyncio
async def test_active_source_changes_coalesce_into_one_persisted_prompt(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    app._running_tasks.add(("master", "task-1"))

    await app._source_changed(("ui/tui.py", "core/loop.py"))
    request = app.state.restart_request
    assert request is not None
    pending_id = request.pending_input_id
    first_revision = app.state.pending_inputs[pending_id or ""].revision

    await app._source_changed(("core/restart.py", "core/loop.py"))

    assert app.state.restart_request is request
    assert request.changed_paths == ("core/loop.py", "core/restart.py", "ui/tui.py")
    assert request.pending_input_id == pending_id
    assert app.state.pending_inputs[pending_id or ""].revision == first_revision + 1
    restored = MasterApplication(config)
    assert restored.state.restart_request is not None
    assert restored.state.restart_request.changed_paths == request.changed_paths


@pytest.mark.asyncio
async def test_restart_prompt_is_concise_and_includes_choices_and_warning(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app._running_tasks.add(("master", "task-1"))

    await app._source_changed(("core/restart.py",))

    request = app.state.restart_request
    assert request is not None and request.pending_input_id is not None
    prompt = app.state.pending_inputs[request.pending_input_id].prompt
    assert prompt == "Source changed: Restart / Wait / Cancel?"


@pytest.mark.asyncio
async def test_restart_now_waits_for_repository_checkpoint(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_lease() -> None:
        async with app.repositories.lease(()) as _:
            entered.set()
            await release.wait()

    lease = asyncio.create_task(hold_lease())
    await entered.wait()
    await app._source_changed(("core/loop.py",))
    request = app.state.restart_request
    assert request is not None and request.pending_input_id is not None
    answer = asyncio.create_task(
        app._answer_pending_input(request.pending_input_id, "restart now")
    )
    await asyncio.sleep(0)
    assert not app.stop_event.is_set()

    release.set()
    await answer
    await lease

    assert app.stop_event.is_set()
    assert request.status is RestartStatus.RESTARTING


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ("restart", "rr"))
async def test_restart_shortcuts_dispatch_pending_restart(tmp_path: Path, command: str) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app._running_tasks.add(("master", "task-1"))
    await app._source_changed(("core/loop.py",))

    await app.handle_input(command)

    assert app.stop_event.is_set()


@pytest.mark.asyncio
async def test_unrelated_input_does_not_dispatch_pending_restart(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app._running_tasks.add(("master", "task-1"))
    await app._source_changed(("core/loop.py",))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision((MasterRoute(MasterIntent.NO_ACTION),))
    )

    await app.handle_input("restart later")

    assert not app.stop_event.is_set()
    app.master_router.route.assert_awaited_once()


@pytest.mark.asyncio
async def test_restart_when_idle_and_cancel_are_durable(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    app._running_tasks.add(("master", "task-1"))
    await app._source_changed(("core/loop.py",))
    request = app.state.restart_request
    assert request is not None and request.pending_input_id is not None

    await app._answer_pending_input(request.pending_input_id, "restart when idle")

    assert request.status is RestartStatus.WAITING_FOR_IDLE
    restored = MasterApplication(config)
    assert restored.state.restart_request is not None
    assert restored.state.restart_request.status is RestartStatus.WAITING_FOR_IDLE

    second = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    second._running_tasks.add(("master", "task-2"))
    second.state.restart_request = None
    second.store.save(second.state)
    await second._source_changed(("ui/tui.py",))
    cancel_request = second.state.restart_request
    assert cancel_request is not None and cancel_request.pending_input_id is not None
    pending_id = cancel_request.pending_input_id
    await second._answer_pending_input(pending_id, "cancel")

    assert second.state.restart_request is None
    assert second.state.pending_inputs[pending_id].status is PendingInputStatus.RESOLVED
    assert MasterApplication(config).state.restart_request is None


@pytest.mark.asyncio
async def test_restart_nonce_handshake_and_failed_replacement_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    await app._source_changed(("core/restart.py",))
    nonce = app._replacement_nonce
    assert nonce is not None

    monkeypatch.setenv("MASTER_RESTART_NONCE", nonce)
    replacement = MasterApplication(config)
    await replacement._reconcile_restart_startup()
    assert replacement.state.restart_request is None

    failed = MasterApplication(config)
    await failed._source_changed(("ui/tui.py",))
    await failed.replacement_failed(OSError("exec unavailable"))
    request = failed.state.restart_request
    assert request is not None
    assert request.status is RestartStatus.FAILED
    assert request.error == "exec unavailable"
    assert request.pending_input_id is not None
    assert failed.state.pending_inputs[request.pending_input_id].status is PendingInputStatus.OPEN
    assert any("remains recoverable" in event.message for event in failed.notifications.history)

    interrupted_root = tmp_path / "interrupted"
    interrupted_root.mkdir()
    interrupted_config = MasterConfig.load(config_file(interrupted_root))
    interrupted = MasterApplication(interrupted_config)
    await interrupted._source_changed(("core/loop.py",))
    monkeypatch.delenv("MASTER_RESTART_NONCE", raising=False)
    manual_start = MasterApplication(interrupted_config)
    await manual_start._reconcile_restart_startup()
    assert manual_start.state.restart_request is not None
    assert manual_start.state.restart_request.status is RestartStatus.FAILED


@pytest.mark.asyncio
async def test_controlled_replacement_preserves_live_session_records() -> None:
    state = RuntimeState()
    persisted: list[bool] = []
    registry = SessionRegistry("true", state, lambda: persisted.append(True))
    record = SessionRecord(
        "worker-1",
        SessionRole.WORKER,
        "master",
        "http://127.0.0.1:1",
        1,
        SessionStatus.IDLE,
        session_id="session-1",
    )
    state.sessions[record.id] = record
    registry.handles[record.id] = SessionHandle(record, OpenCodeClient(record.url), "prompt")
    registry.preserve_sessions = True

    await registry.stop(record.id)

    assert record.id in registry.handles
    assert state.sessions[record.id].status is SessionStatus.IDLE
    assert persisted


def test_controlled_replacement_passes_nonce_to_exec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: dict[str, Any] = {}

    def execve(executable: str, arguments: list[str], environment: dict[str, str]) -> None:
        called.update(executable=executable, arguments=arguments, environment=environment)

    monkeypatch.setattr("master.__main__.os.execve", execve)

    _replace_process("nonce-1")

    assert called["environment"]["MASTER_RESTART_NONCE"] == "nonce-1"


@pytest.mark.asyncio
async def test_repository_coordinator_exposes_lease_checkpoint() -> None:
    coordinator = RepositoryCoordinator()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold() -> None:
        async with coordinator.lease(()) as _:
            entered.set()
            await release.wait()

    lease = asyncio.create_task(hold())
    await entered.wait()
    checkpoint = asyncio.create_task(coordinator.wait_for_checkpoint())
    await asyncio.sleep(0)
    assert coordinator.has_active_leases
    assert not checkpoint.done()

    release.set()
    await lease
    await checkpoint
    assert not coordinator.has_active_leases
