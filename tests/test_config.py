from __future__ import annotations

from pathlib import Path

import pytest

from master.config import MasterConfig, ProjectConfig


def write_config(path: Path, project_path: Path, extra: str = "") -> Path:
    path.write_text(
        f"""[master]
data_dir = "runtime-data"
opencode_command = "true"
{extra}

[voice]
enabled = false

[[projects]]
name = "alpha"
path = "{project_path}"
aliases = ["a"]
max_workers = 3
""",
        encoding="utf-8",
    )
    return path


def test_load_config_resolves_paths(tmp_path: Path) -> None:
    config = MasterConfig.load(write_config(tmp_path / "master.toml", tmp_path))

    assert config.root == tmp_path
    assert config.data_dir == tmp_path / "runtime-data"
    assert config.project("a").name == "alpha"
    assert config.project("alpha").max_workers == 3
    assert config.validate_runtime() == []


def test_project_worker_limit_defaults_to_four(tmp_path: Path) -> None:
    path = tmp_path / "master.toml"
    path.write_text(f'[[projects]]\nname = "alpha"\npath = "{tmp_path}"\n', encoding="utf-8")

    config = MasterConfig.load(path)

    assert config.project("alpha").max_workers == 4


def test_global_worker_limit_allows_twelve_and_rejects_higher_values(tmp_path: Path) -> None:
    allowed = MasterConfig.load(
        write_config(tmp_path / "allowed.toml", tmp_path, "max_total_workers = 12")
    )
    rejected_path = write_config(
        tmp_path / "rejected.toml", tmp_path, "max_total_workers = 13"
    )

    assert allowed.max_total_workers == 12
    with pytest.raises(ValueError, match="max_total_workers must be between 1 and 12"):
        MasterConfig.load(rejected_path)


def test_global_worker_limit_defaults_to_twelve(tmp_path: Path) -> None:
    config = MasterConfig.load(write_config(tmp_path / "master.toml", tmp_path))

    assert config.max_total_workers == 12


def test_global_worker_limit_preserves_minimum_of_one(tmp_path: Path) -> None:
    config = MasterConfig.load(
        write_config(tmp_path / "master.toml", tmp_path, "max_total_workers = 0")
    )

    assert config.max_total_workers == 1


def test_task_update_visibility_defaults_off_and_can_be_configured(tmp_path: Path) -> None:
    default = MasterConfig.load(write_config(tmp_path / "default.toml", tmp_path))
    enabled = MasterConfig.load(
        write_config(tmp_path / "enabled.toml", tmp_path, "show_task_updates = true")
    )

    assert default.show_task_updates is False
    assert enabled.show_task_updates is True


def test_project_bootstrap_and_branches_loaded(tmp_path: Path) -> None:
    path = write_config(tmp_path / "master.toml", tmp_path)
    with path.open("a", encoding="utf-8") as f:
        f.write('bootstrap = "python -m venv .venv"\n')
        f.write('branches = ["main", "develop"]\n')
        f.write('default_branch = "develop"\n')
    config = MasterConfig.load(path)
    p = config.project("alpha")
    assert p.bootstrap == "python -m venv .venv"
    assert p.branches == ("main", "develop")
    assert p.default_branch == "develop"


def test_project_new_fields_default_to_none_and_empty(tmp_path: Path) -> None:
    config = MasterConfig.load(write_config(tmp_path / "master.toml", tmp_path))
    p = config.project("alpha")
    assert p.bootstrap is None
    assert p.branches == ()
    assert p.default_branch is None


def test_add_project(tmp_path: Path) -> None:
    config = MasterConfig.load(write_config(tmp_path / "master.toml", tmp_path))
    new_project = ProjectConfig(name="beta", path=tmp_path)
    updated = config.add_project(new_project)
    assert len(updated.projects) == 2
    assert updated.project("beta").name == "beta"
    assert len(config.projects) == 1


def test_update_project(tmp_path: Path) -> None:
    config = MasterConfig.load(write_config(tmp_path / "master.toml", tmp_path))
    updated = config.update_project("alpha", default_branch="develop")
    assert updated.project("alpha").default_branch == "develop"
    assert config.project("alpha").default_branch is None


def test_config_save_roundtrips(tmp_path: Path) -> None:
    path = write_config(tmp_path / "master.toml", tmp_path)
    config = MasterConfig.load(path)
    new_project = ProjectConfig(
        name="beta", path=tmp_path,
        bootstrap="pip install -e .",
        branches=("main", "develop"),
        default_branch="main",
    )
    updated = config.add_project(new_project)
    updated.save(path)
    reloaded = MasterConfig.load(path)
    assert len(reloaded.projects) == 2
    beta = reloaded.project("beta")
    assert beta.bootstrap == "pip install -e ."
    assert beta.branches == ("main", "develop")
    assert beta.default_branch == "main"


def test_config_save_preserves_settings(tmp_path: Path) -> None:
    path = write_config(tmp_path / "master.toml", tmp_path, "routing_timeout = 25.0")
    config = MasterConfig.load(path)
    config.save(path)
    reloaded = MasterConfig.load(path)
    assert reloaded.routing_timeout == 25.0


def test_config_requires_projects(tmp_path: Path) -> None:
    path = tmp_path / "master.toml"
    path.write_text("[master]\ndata_dir = 'data'\n", encoding="utf-8")

    with pytest.raises(ValueError, match="at least one"):
        MasterConfig.load(path)


def test_config_rejects_missing_project_path(tmp_path: Path) -> None:
    path = write_config(tmp_path / "master.toml", tmp_path / "missing")

    with pytest.raises(ValueError, match="do not exist"):
        MasterConfig.load(path)


def test_config_rejects_duplicate_names(tmp_path: Path) -> None:
    path = write_config(tmp_path / "master.toml", tmp_path)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f'\n[[projects]]\nname = "alpha"\npath = "{tmp_path}"\n')

    with pytest.raises(ValueError, match="unique"):
        MasterConfig.load(path)


def test_runtime_validation_reports_missing_commands(tmp_path: Path) -> None:
    path = write_config(tmp_path / "master.toml", tmp_path)
    config = MasterConfig.load(path)
    object.__setattr__(config, "opencode_command", "definitely-not-a-real-command")

    assert "OpenCode executable not found" in config.validate_runtime()[0]


def test_layout_config_defaults() -> None:
    from master.config import LayoutConfig
    lc = LayoutConfig()
    assert lc.left_width == "1fr"
    assert lc.right_width == "1fr"
    assert lc.queue_height == "2fr"
    assert lc.stream_height == "3fr"


def test_model_config_has_researcher() -> None:
    from master.config import ModelConfig
    mc = ModelConfig()
    assert mc.researcher is None


def test_master_config_has_layout(tmp_path: Path) -> None:
    from master.config import MasterConfig, LayoutConfig
    toml_content = (
        '[master]\n'
        '[[projects]]\n'
        'name = "app"\n'
        f'path = "{tmp_path}"\n'
    )
    toml_path = tmp_path / "master.toml"
    toml_path.write_text(toml_content)
    config = MasterConfig.load(toml_path)
    assert isinstance(config.layout, LayoutConfig)
    assert config.layout.left_width == "1fr"


def test_master_config_loads_layout_from_toml(tmp_path: Path) -> None:
    from master.config import MasterConfig
    toml_content = (
        '[master]\n'
        '[[projects]]\n'
        'name = "app"\n'
        f'path = "{tmp_path}"\n'
        '[layout]\n'
        'left_width = "2fr"\n'
        'right_width = "3fr"\n'
    )
    toml_path = tmp_path / "master.toml"
    toml_path.write_text(toml_content)
    config = MasterConfig.load(toml_path)
    assert config.layout.left_width == "2fr"
    assert config.layout.right_width == "3fr"


def test_master_config_loads_researcher_model(tmp_path: Path) -> None:
    from master.config import MasterConfig
    toml_content = (
        '[master]\n'
        '[[projects]]\n'
        'name = "app"\n'
        f'path = "{tmp_path}"\n'
        '[models]\n'
        'researcher = "claude-sonnet-5"\n'
    )
    toml_path = tmp_path / "master.toml"
    toml_path.write_text(toml_content)
    config = MasterConfig.load(toml_path)
    assert config.models.researcher == "claude-sonnet-5"
