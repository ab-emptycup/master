from __future__ import annotations

from pathlib import Path

import pytest

from master.config import MasterConfig


def write_config(path: Path, project_path: Path, extra: str = "") -> Path:
    path.write_text(
        f"""[master]
data_dir = "runtime-data"
opencode_command = "true"
{extra}

[[projects]]
name = "alpha"
path = "{project_path}"
""",
        encoding="utf-8",
    )
    return path


def test_backends_default_all_roles_to_acp(tmp_path: Path) -> None:
    config = MasterConfig.load(write_config(tmp_path / "master.toml", tmp_path))

    assert config.backends.router == "acp"
    assert config.backends.planner == "acp"
    assert config.backends.worker == "acp"
    assert config.backends.researcher == "acp"


def test_backends_parsed_from_toml(tmp_path: Path) -> None:
    config = MasterConfig.load(
        write_config(
            tmp_path / "master.toml",
            tmp_path,
            '[backends]\nplanner = "openai-agents"\nworker = "openai-agents"',
        )
    )

    assert config.backends.router == "acp"
    assert config.backends.planner == "openai-agents"
    assert config.backends.worker == "openai-agents"
    assert config.backends.researcher == "acp"


def test_backends_reject_unknown_backend_name(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown backend"):
        MasterConfig.load(
            write_config(
                tmp_path / "master.toml",
                tmp_path,
                '[backends]\nworker = "not-a-real-backend"',
            )
        )


def test_backends_for_role_returns_backend_by_role_enum(tmp_path: Path) -> None:
    from master.core.enums import Role

    config = MasterConfig.load(
        write_config(
            tmp_path / "master.toml",
            tmp_path,
            '[backends]\nworker = "openai-agents"',
        )
    )

    assert config.backends.for_role(Role.WORKER) == "openai-agents"
    assert config.backends.for_role(Role.PLANNER) == "acp"
    assert config.backends.for_role(Role.MASTER) == "acp"  # maps to 'router' field
    assert config.backends.for_role(Role.RESEARCHER) == "acp"
