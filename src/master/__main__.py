from __future__ import annotations

import argparse
import asyncio
import errno
import json
import os
import re
import signal
import socket
import subprocess
import sys
import termios
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from pathlib import Path

from master import __version__
from master.config import MASTER_COMPACTION_CONFIG, MIN_OPENCODE_VERSION, MasterConfig
from master.core.loop import MasterApplication, enqueue_input
from master.core.models import SessionStatus
from master.core.state import StateStore
from master.monitor import run_monitor
from master.tracking.backlog import BacklogStore
from master.tracking.tasks import Task, TaskKind, TaskSource, TaskState


@contextmanager
def preserve_terminal_input() -> Iterator[None]:
    if not sys.stdin.isatty():
        yield
        return

    fd = sys.stdin.fileno()
    try:
        original = termios.tcgetattr(fd)
    except termios.error:
        yield
        return

    restored = False

    def restore() -> None:
        nonlocal restored
        if restored:
            return
        while True:
            try:
                termios.tcsetattr(fd, termios.TCSANOW, original)
                restored = True
                return
            except termios.error as exc:
                if not exc.args or exc.args[0] != errno.EINTR:
                    raise

    previous_handlers: dict[int, signal.Handlers] = {}

    def restore_before_signal(signum: int, frame: object) -> None:
        with suppress(termios.error):
            restore()
        previous = previous_handlers[signum]
        signal.signal(signum, previous)
        if callable(previous):
            previous(signum, frame)
        elif previous == signal.SIG_DFL:
            os.kill(os.getpid(), signum)

    for signum in (signal.SIGHUP, signal.SIGQUIT, signal.SIGTERM):
        previous = signal.getsignal(signum)
        if previous == signal.SIG_DFL:
            previous_handlers[signum] = previous
            signal.signal(signum, restore_before_signal)

    try:
        yield
    finally:
        active_exception = sys.exception()
        try:
            restore()
        except termios.error:
            if active_exception is None:
                raise
        finally:
            for signum, previous in previous_handlers.items():
                if signal.getsignal(signum) is restore_before_signal:
                    signal.signal(signum, previous)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="master", description="OpenCode agent orchestrator")
    parser.add_argument("--config", type=Path, default=Path("master.toml"))
    parser.add_argument("--version", action="version", version=__version__)
    subparsers = parser.add_subparsers(dest="command")

    run = subparsers.add_parser("run", help="run the orchestrator")
    run.add_argument("--no-input", action="store_true", help="disable terminal text input")
    run.add_argument("--no-voice", action="store_true", help="disable configured voice input")
    run.add_argument("--no-restart", action="store_true", help="disable source auto-restart")

    send = subparsers.add_parser("send", help="queue input for a running orchestrator")
    send.add_argument("text", nargs="+", help="input text")

    sessions = subparsers.add_parser("sessions", help="list attachable OpenCode sessions")
    sessions.add_argument("--all", action="store_true", help="include stopped sessions")

    for alias in ("monitor", "logs"):
        sub = subparsers.add_parser(alias, help="show and follow orchestrator status")
        sub.add_argument("--project", help="filter by project name or alias")
        sub.add_argument("--task", help="filter by task id")
        sub.add_argument("--json", action="store_true", help="emit versioned NDJSON")
        sub.add_argument("--no-follow", action="store_true", help="print one snapshot and exit")
        sub.add_argument("--internal", action="store_true", help="include internal diagnostics")

    subparsers.add_parser("doctor", help="validate configuration and runtime dependencies")

    backlog = subparsers.add_parser("backlog", help="inspect or edit project backlogs")
    backlog_subparsers = backlog.add_subparsers(dest="backlog_command", required=True)
    backlog_list = backlog_subparsers.add_parser("list")
    backlog_list.add_argument("project", nargs="?")
    backlog_add = backlog_subparsers.add_parser("add")
    backlog_add.add_argument("project")
    backlog_add.add_argument("title")
    backlog_add.add_argument("--description", default="")
    backlog_add.add_argument("--kind", choices=[item.value for item in TaskKind], default="feature")
    backlog_add.add_argument(
        "--source", choices=[item.value for item in TaskSource], default="manual"
    )
    backlog_add.add_argument("--priority", type=int)
    backlog_state = backlog_subparsers.add_parser("state")
    backlog_state.add_argument("project")
    backlog_state.add_argument("task_id")
    backlog_state.add_argument("state", choices=[item.value for item in TaskState])
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = MasterConfig.load(args.config)
        command = args.command or "run"
        if command == "run":
            voice_override = False if getattr(args, "no_voice", False) else None
            if voice_override is False:
                config = replace(config, voice=replace(config.voice, enabled=False))
            if getattr(args, "no_restart", False):
                config = replace(config, auto_restart=False)
            app = (
                MasterApplication(config)
                if voice_override is None
                else MasterApplication(config, voice_override=voice_override)
            )
            interactive = not getattr(args, "no_input", False)
            terminal_guard = preserve_terminal_input() if interactive else nullcontext()
            with terminal_guard:
                replacement_nonce = asyncio.run(app.run(interactive=interactive))
            if replacement_nonce is not None:
                try:
                    _replace_process(replacement_nonce)
                except OSError as exc:
                    asyncio.run(app.replacement_failed(exc))
                    print(f"master: process replacement failed: {exc}", file=sys.stderr)
                    return 1
            return 0
        if command == "send":
            path = enqueue_input(config, " ".join(args.text))
            print(f"queued {path.name}")
            return 0
        if command == "sessions":
            return _sessions(config, include_all=args.all)
        if command in {"monitor", "logs"}:
            return run_monitor(
                config,
                project=args.project,
                task_id=args.task,
                json_output=args.json,
                follow=not args.no_follow,
                internal=args.internal,
            )
        if command == "doctor":
            return _doctor(config)
        if command == "backlog":
            return _backlog(config, args)
        parser.error(f"unknown command: {command}")
    except (FileNotFoundError, KeyError, RuntimeError, ValueError) as exc:
        print(f"master: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 2


def _replace_process(nonce: str) -> None:
    environment = os.environ.copy()
    environment["MASTER_RESTART_NONCE"] = nonce
    os.execve(sys.executable, [sys.executable, *sys.argv], environment)


def _sessions(config: MasterConfig, include_all: bool) -> int:
    state = StateStore(config.data_dir / "state").load()
    records = sorted(state.sessions.values(), key=lambda item: item.started_at)
    if not include_all:
        records = [
            item
            for item in records
            if item.status not in {SessionStatus.STOPPED, SessionStatus.FAILED}
        ]
    print("PORT  ROLE     PROJECT  TASK  STATUS  ATTACH")
    for item in records:
        task = item.task_id or "-"
        print(
            f"{item.port:<5} {item.role.value:<8} {item.project:<8} "
            f"{task:<5} {item.status.value:<7} opencode attach {item.url}"
        )
    return 0


def _doctor(config: MasterConfig) -> int:
    errors = config.validate_runtime()
    errors.extend(_project_base_errors(config))
    version: tuple[int, int, int] | None = None
    if not errors:
        try:
            version = _opencode_version(config.opencode_command)
        except RuntimeError as exc:
            errors.append(str(exc))
        if version is not None and version < MIN_OPENCODE_VERSION:
            minimum = ".".join(map(str, MIN_OPENCODE_VERSION))
            errors.append(
                f"OpenCode >={minimum} is required for structured output and native compaction "
                f"(found {'.'.join(map(str, version))})"
            )
        elif version is not None:
            errors.extend(_opencode_capability_errors(config.opencode_command, config.root))
    if errors:
        for error in errors:
            print(f"error: {error}")
        return 1
    print(f"configuration: ok ({len(config.projects)} projects)")
    print(f"data directory: {config.data_dir}")
    assert version is not None
    print(f"OpenCode: {'.'.join(map(str, version))} (required API capabilities available)")
    print("runtime dependencies: ok")
    return 0


def _project_base_errors(config: MasterConfig) -> list[str]:
    errors: list[str] = []
    for project in config.projects:
        inside = subprocess.run(
            ["git", "-C", str(project.path), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            check=False,
        )
        if inside.returncode != 0:
            continue
        if project.base_branch is None:
            symbolic = subprocess.run(
                ["git", "-C", str(project.path), "symbolic-ref", "-q", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            if symbolic.returncode != 0 or not symbolic.stdout.strip():
                errors.append(
                    f"project {project.name} base checkout is detached; configure base_branch"
                )
            continue
        resolved = subprocess.run(
            [
                "git",
                "-C",
                str(project.path),
                "rev-parse",
                "--verify",
                f"{project.base_branch}^{{commit}}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if resolved.returncode != 0:
            errors.append(
                f"project {project.name} base branch does not resolve: {project.base_branch}"
            )
    return errors


def _opencode_capability_errors(command: str, cwd: Path) -> list[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    environment = os.environ.copy()
    environment.pop("OPENCODE_SERVER_USERNAME", None)
    environment.pop("OPENCODE_SERVER_PASSWORD", None)
    try:
        process = subprocess.Popen(
            [command, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=environment,
        )
    except OSError as exc:
        return [f"unable to start OpenCode capability probe: {exc}"]

    document: object | None = None
    deadline = time.monotonic() + 5
    try:
        while time.monotonic() < deadline and process.poll() is None:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/doc", timeout=0.25
                ) as response:
                    document = json.load(response)
                break
            except (OSError, TimeoutError, urllib.error.URLError, json.JSONDecodeError):
                time.sleep(0.1)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    if not isinstance(document, dict):
        return ["OpenCode capability probe could not read the server API document"]
    return _opencode_document_errors(document)


def _opencode_document_errors(document: dict[str, object]) -> list[str]:
    try:
        schemas = document["components"]["schemas"]
        operation = document["paths"]["/session/{sessionID}/message"]["post"]
        request_schema = operation["requestBody"]["content"]["application/json"]["schema"]
        response_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        format_schema = schemas["OutputFormatJsonSchema"]
        assistant_schema = schemas["AssistantMessage"]
        compaction_schema = schemas["Config"]["properties"]["compaction"]
    except (KeyError, TypeError):
        return ["OpenCode server API does not expose the required structured prompt contract"]

    errors: list[str] = []
    request_text = json.dumps((request_schema, format_schema), sort_keys=True)
    if '"format"' not in request_text or '"json_schema"' not in request_text:
        errors.append("OpenCode server API does not advertise JSON-schema prompt requests")
    response_text = json.dumps((response_schema, assistant_schema), sort_keys=True)
    if '"structured"' not in response_text or "StructuredOutputError" not in response_text:
        errors.append("OpenCode server API does not advertise structured response metadata")
    compaction_properties = (
        compaction_schema.get("properties") if isinstance(compaction_schema, dict) else None
    )
    required_compaction = set(MASTER_COMPACTION_CONFIG)
    if not isinstance(compaction_properties, dict) or not required_compaction.issubset(
        compaction_properties
    ):
        errors.append("OpenCode does not advertise the required native compaction settings")
    return errors


def _opencode_version(command: str) -> tuple[int, int, int]:
    try:
        result = subprocess.run(
            [command, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"unable to run {command} --version: {exc}") from exc
    output = f"{result.stdout}\n{result.stderr}"
    match = re.search(r"(?<!\d)(\d+)\.(\d+)\.(\d+)(?!\d)", output)
    if result.returncode != 0 or match is None:
        raise RuntimeError(f"unable to detect OpenCode version from {command} --version")
    return tuple(int(value) for value in match.groups())


def _backlog(config: MasterConfig, args: argparse.Namespace) -> int:
    store = BacklogStore(config.data_dir / "backlogs")
    if args.backlog_command == "list":
        projects = [config.project(args.project)] if args.project else list(config.projects)
        for project in projects:
            for task in store.for_project(project.name).load():
                print(
                    f"{project.name:<12} {task.state.value:<8} {task.priority:<4} "
                    f"{task.id}  {task.title}"
                )
        return 0
    project = config.project(args.project)
    backlog = store.for_project(project.name)
    if args.backlog_command == "add":
        task = Task.create(
            args.title,
            args.description,
            TaskKind(args.kind),
            TaskSource(args.source),
            args.priority,
        )
        backlog.add(task)
        print(task.id)
        return 0
    current = backlog.get(args.task_id)
    target = TaskState(args.state)
    if current.state is target:
        return 0
    updated = backlog.transition(args.task_id, target)
    print(f"{updated.id}: {updated.state.value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
