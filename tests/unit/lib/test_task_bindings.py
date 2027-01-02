# SPDX-FileCopyrightText: 2027 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Task bindings are operator-owned grants, not disposable task directories."""

from pathlib import Path
from unittest.mock import patch

import pytest

from terok.lib.core.projects import load_project
from terok.lib.orchestration.environment import build_task_env_and_volumes
from terok.lib.orchestration.tasks import load_task_meta, task_delete, task_new
from terok.lib.util.host_cmd import WORKSPACE_SEED_PENDING
from tests.test_utils import mock_git_config, project_env
from tests.testnet import EXAMPLE_UPSTREAM_URL

_PROJECT = "bindings"
_WORKSPACE = "/workspace"
_TARGET = "/reference"
_NESTED = "/workspace/cache"


def test_task_snapshots_defaults_and_appends_cli_binds(tmp_path: Path) -> None:
    """Project-relative defaults and caller-relative overrides have distinct roots."""
    yaml = f"project:\n  id: {_PROJECT}\nrun:\n  workspace: work\n  volumes:\n    - notes:{_TARGET}:ro\n"
    with mock_git_config(), project_env(yaml, project_name=_PROJECT):
        project = load_project(_PROJECT)
        (project.root / "work").mkdir()
        (project.root / "notes").write_text("reference")
        tid = task_new(_PROJECT, workspace=tmp_path, volumes=[f"{tmp_path}:{_NESTED}:rw"])
        meta, _ = load_task_meta(_PROJECT, tid)
        saved = meta["launch_bindings"]
        assert saved["workspace"] == str(tmp_path)
        assert saved["workspace_container_path"] == _WORKSPACE
        assert saved["volumes"] == [
            f"{project.root / 'notes'}:{_TARGET}:ro",
            f"{tmp_path}:{_NESTED}",
        ]
        owned = Path(meta["workspace"])
        assert owned != tmp_path
        assert not (owned / WORKSPACE_SEED_PENDING).exists()


def test_delete_preserves_operator_sources(tmp_path: Path) -> None:
    """Deleting a task deletes its managed tree, never its workspace or extra bind."""
    source = tmp_path / "operator-work"
    source.mkdir()
    marker = source / "keep"
    marker.write_text("keep")
    with mock_git_config(), project_env(f"project:\n  id: {_PROJECT}\n", project_name=_PROJECT):
        tid = task_new(_PROJECT, workspace=source, volumes=[f"{marker}:{_TARGET}:ro"])
        meta, _ = load_task_meta(_PROJECT, tid)
        with patch("terok_executor.AgentRunner.capture_logs", return_value=False):
            task_delete(_PROJECT, tid)
        assert marker.read_text() == "keep"
        assert not Path(meta["workspace"]).exists()


def test_recreation_uses_snapshot_and_skips_git_setup(tmp_path: Path, capsys) -> None:
    """A sealed operator workspace remains live and the project repo cannot modify it."""
    yaml = f"project:\n  id: {_PROJECT}\n  isolation: sealed\ngit:\n  upstream_url: {EXAMPLE_UPSTREAM_URL}\n"
    with mock_git_config(), project_env(yaml, project_name=_PROJECT):
        tid = task_new(_PROJECT, workspace=tmp_path, volumes=[f"{tmp_path}:{_TARGET}:ro"])
        project = load_project(_PROJECT)
        with (
            patch("terok.lib.core.config.get_vault_bypass", return_value=True),
            patch("terok.lib.orchestration.environment._security_mode_env_and_volumes") as git,
            patch("terok.lib.orchestration.environment._needs_initial_clone") as seed,
        ):
            _, volumes, _, _ = build_task_env_and_volumes(project, tid)
        git.assert_not_called()
        seed.assert_not_called()
        workspace = next(v for v in volumes if v.container_path == _WORKSPACE)
        assert workspace.host_path == tmp_path
        assert workspace.live
        warning = capsys.readouterr().err
        assert "live read-write" in warning
        assert "live read-only" in warning


def test_removed_operator_workspace_blocks_recreation(tmp_path: Path) -> None:
    """Do not silently create an empty replacement for an unavailable source."""
    source = tmp_path / "removed"
    source.mkdir()
    with mock_git_config(), project_env(f"project:\n  id: {_PROJECT}\n", project_name=_PROJECT):
        tid = task_new(_PROJECT, workspace=source)
        source.rmdir()
        with pytest.raises(FileNotFoundError):
            build_task_env_and_volumes(load_project(_PROJECT), tid)
        assert not source.exists()


def test_duplicate_default_and_cli_target_refused_before_task_creation(tmp_path: Path) -> None:
    """Appending defaults must not accidentally pick one of two bindings to a target."""
    yaml = f"project:\n  id: {_PROJECT}\nrun:\n  volumes:\n    - {tmp_path}:{_TARGET}:ro\n"
    with mock_git_config(), project_env(yaml, project_name=_PROJECT):
        project = load_project(_PROJECT)
        with pytest.raises(ValueError, match="Duplicate"):
            task_new(_PROJECT, volumes=[f"{tmp_path}:{_TARGET}:rw"])
        assert not project.tasks_root.exists()
