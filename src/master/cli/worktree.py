"""CLI worktree management — create and destroy named development worktrees."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

WORKTREES_BASE = "projects"


def worktree_root(project_path: Path, project_name: str) -> Path:
    return project_path / WORKTREES_BASE / project_name


def worktree_path(project_path: Path, project_name: str, name: str) -> Path:
    return worktree_root(project_path, project_name) / name


def _run(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, check=False, cwd=cwd)


def _pip(venv_path: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    pip = venv_path / "bin" / "pip"
    return subprocess.run(
        [str(pip), *args],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
    )


def create(
    project_path: Path, project_name: str, name: str,
    from_branch: str, at: Path | None = None,
) -> int:
    wt = Path(at) if at else worktree_path(project_path, project_name, name)
    if wt.exists():
        print(f"error: {wt} already exists", file=sys.stderr)
        return 1

    wt.parent.mkdir(parents=True, exist_ok=True)

    # resolve the base ref
    ref = f"{from_branch}^{{commit}}"
    check = _run(["git", "-C", str(project_path), "rev-parse", "--verify", ref])
    if check.returncode != 0:
        print(f"error: branch '{from_branch}' does not exist", file=sys.stderr)
        return 1

    # create branch + worktree
    result = _run([
        "git", "-C", str(project_path), "worktree", "add", "-b", name, str(wt), from_branch,
    ])
    if result.returncode != 0:
        print(f"error: git worktree add failed:\n{result.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"worktree  {wt}")

    # create venv
    import venv

    print("venv      creating...", end="", flush=True)
    venv.create(wt / ".venv", with_pip=True, clear=True)
    print(f"\rvenv      {wt / '.venv'}")

    # install package in dev mode
    print("install   pip install -e '.[dev]'...", end="", flush=True)
    pip_result = _pip(wt / ".venv", "install", "-e", ".[dev]", cwd=wt)
    if pip_result.returncode != 0:
        print(f"\nerror: pip install failed:\n{pip_result.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"\rinstall   done{' ' * 30}")

    print(f"ready     cd {wt} && . .venv/bin/activate")
    return 0


def destroy(project_path: Path, project_name: str, name: str) -> int:
    wt = worktree_path(project_path, project_name, name)

    # remove git worktree
    result = _run(["git", "-C", str(project_path), "worktree", "remove", "--force", str(wt)])
    if result.returncode != 0:
        if "is not a working tree" in result.stderr or "No such file" in result.stderr:
            print("worktree  not registered (cleaning up directory)", file=sys.stderr)
        else:
            print(f"error: git worktree remove failed:\n{result.stderr.strip()}", file=sys.stderr)
            return 1

    # delete branch
    branch_result = _run(["git", "-C", str(project_path), "branch", "-D", name])
    if branch_result.returncode == 0:
        print(f"branch    deleted '{name}'")
    else:
        print(f"branch    '{name}' not found or not deleted")

    # clean up directory if it still exists
    if wt.exists():
        import shutil

        shutil.rmtree(wt)
        print(f"cleanup   removed {wt}")
    else:
        print(f"cleanup   {wt} already gone")

    # prune stale worktree refs
    _run(["git", "-C", str(project_path), "worktree", "prune"])
    print("done")
    return 0


def bootstrap(project_path: Path, project_name: str, name: str) -> int:
    """Bootstrap an existing worktree that lacks a venv."""
    wt = worktree_path(project_path, project_name, name)
    if not wt.exists():
        print(f"error: {wt} does not exist", file=sys.stderr)
        return 1

    venv_path = wt / ".venv"
    if venv_path.exists():
        print(f"venv      {venv_path} already exists, reinstalling...")
    else:
        print("venv      creating...", end="", flush=True)

    import venv

    venv.create(venv_path, with_pip=True, clear=True)
    print(f"\rvenv      {venv_path}{' ' * 20}")

    print("install   pip install -e '.[dev]'...", end="", flush=True)
    pip_result = _pip(venv_path, "install", "-e", ".[dev]", cwd=wt)
    if pip_result.returncode != 0:
        print(f"\nerror: pip install failed:\n{pip_result.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"\rinstall   done{' ' * 30}")

    print(f"ready     cd {wt} && . .venv/bin/activate")
    return 0
