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
from pathlib import Path

from master import __version__
from master.config import MASTER_COMPACTION_CONFIG, MIN_OPENCODE_VERSION, MasterConfig
from master.daemon import MasterDaemon, write_pid_file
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

    subparsers.add_parser("run", help="run the orchestrator")
    subparsers.add_parser("stop", help="stop the master daemon")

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

    worktree = subparsers.add_parser("worktree", help="manage named development worktrees")
    worktree_sub = worktree.add_subparsers(dest="worktree_command", required=True)
    wt_create = worktree_sub.add_parser("create", help="create a worktree with venv and deps")
    wt_create.add_argument("name", help="worktree / branch name")
    wt_create.add_argument(
        "--from", dest="from_branch", default="main", help="base branch (default: main)",
    )
    wt_create.add_argument("--at", type=Path, help="worktree path (default: projects/<project>/<name>)")
    wt_create.add_argument("--project", help="project name (default: first project)")
    wt_destroy = worktree_sub.add_parser("destroy", help="remove worktree, branch, and venv")
    wt_destroy.add_argument("name", help="worktree / branch name")
    wt_destroy.add_argument("--project", help="project name (default: first project)")
    wt_bootstrap = worktree_sub.add_parser(
        "bootstrap", help="set up venv and deps for an existing worktree",
    )
    wt_bootstrap.add_argument("name", help="worktree name")
    wt_bootstrap.add_argument("--project", help="project name (default: first project)")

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


def _can_connect_to_daemon(data_dir: Path) -> bool:
    """Check if a daemon is alive and accepting connections."""
    sock_path = data_dir / "master.sock"
    if not sock_path.exists():
        return False
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(2)
        sock.connect(str(sock_path))
        sock.sendall(json.dumps({"command": "status"}).encode() + b"\n")
        data = sock.recv(4096)
        sock.close()
        resp = json.loads(data)
        return resp.get("status") == "ok"
    except Exception:
        return False


def _fork_daemon(config: MasterConfig) -> None:
    """Double-fork the daemon into the background."""
    pid = os.fork()
    if pid > 0:
        sock_path = config.data_dir / "master.sock"
        for _ in range(50):  # 5 seconds
            time.sleep(0.1)
            if sock_path.exists():
                return
        raise RuntimeError("daemon did not start within 5 seconds")

    os.setsid()
    pid2 = os.fork()
    if pid2 > 0:
        os._exit(0)

    config.data_dir.mkdir(parents=True, exist_ok=True)
    log_path = config.data_dir / "master.log"
    log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    os.dup2(log_fd, 1)
    os.dup2(log_fd, 2)
    dev_null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(dev_null, 0)
    os.close(log_fd)
    os.close(dev_null)

    write_pid_file(config.data_dir)

    daemon = MasterDaemon(config)
    asyncio.run(daemon.run())
    os._exit(0)


def _run_tui_client(config: MasterConfig) -> None:
    """Connect a TUI client to the running daemon."""
    from master.ui.client import TUIClient

    socket_path = config.data_dir / "master.sock"
    client = TUIClient(socket_path)

    async def _run() -> None:
        await client.connect()
        try:
            head = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=config.root, capture_output=True, text=True,
            )
            version = head.stdout.strip() if head.returncode == 0 else "unknown"
        except Exception:
            version = "unknown"

        await client.run(
            projects=tuple(p.name for p in config.projects),
            version=version,
        )

    asyncio.run(_run())


def _stop_daemon(config: MasterConfig) -> int:
    """Send stop command to running daemon."""
    if not _can_connect_to_daemon(config.data_dir):
        print("No daemon running.")
        return 1
    sock_path = config.data_dir / "master.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(sock_path))
    sock.sendall(json.dumps({"command": "stop"}).encode() + b"\n")
    sock.recv(4096)
    sock.close()
    print("Daemon stopping.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = MasterConfig.load(args.config)
        command = args.command or "run"
        if command == "run":
            if not _can_connect_to_daemon(config.data_dir):
                _fork_daemon(config)
            terminal_guard = preserve_terminal_input() if sys.stdin.isatty() else nullcontext()
            with terminal_guard:
                _run_tui_client(config)
            return 0
        if command == "stop":
            return _stop_daemon(config)
        if command == "send":
            path = _enqueue_input(config, " ".join(args.text))
            print(f"queued {path.name}")
            return 0
        if command == "sessions":
            print("sessions command not yet available in v2", file=sys.stderr)
            return 1
        if command in {"monitor", "logs"}:
            print("monitor command not yet available in v2", file=sys.stderr)
            return 1
        if command == "doctor":
            return _doctor(config)
        if command == "worktree":
            return _worktree(config, args)
        if command == "backlog":
            return _backlog(config, args)
        parser.error(f"unknown command: {command}")
    except (FileNotFoundError, KeyError, RuntimeError, ValueError) as exc:
        print(f"master: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 2


def _enqueue_input(config: MasterConfig, text: str) -> Path:
    from uuid import uuid4
    inbox = config.data_dir / "state" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    identifier = uuid4().hex
    temporary = inbox / f".{identifier}.tmp"
    destination = inbox / f"{identifier}.json"
    temporary.write_text(json.dumps({"text": text}) + "\n", encoding="utf-8")
    temporary.replace(destination)
    return destination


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
        if project.default_branch is None:
            symbolic = subprocess.run(
                ["git", "-C", str(project.path), "symbolic-ref", "-q", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            if symbolic.returncode != 0 or not symbolic.stdout.strip():
                errors.append(
                    f"project {project.name} base checkout is detached; configure default_branch"
                )
            continue
        resolved = subprocess.run(
            [
                "git",
                "-C",
                str(project.path),
                "rev-parse",
                "--verify",
                f"refs/heads/{project.default_branch}^{{commit}}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if resolved.returncode != 0:
            errors.append(
                f"project {project.name} default branch does not resolve: {project.default_branch}"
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


def _worktree(config: MasterConfig, args: argparse.Namespace) -> int:
    from master.cli.worktree import bootstrap, create, destroy

    project = config.project(args.project) if args.project else config.projects[0]
    if args.worktree_command == "create":
        return create(project.path, project.name, args.name, args.from_branch, at=args.at)
    if args.worktree_command == "destroy":
        return destroy(project.path, project.name, args.name)
    if args.worktree_command == "bootstrap":
        return bootstrap(project.path, project.name, args.name)
    return 2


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
            (args.kind),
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
