# SPDX-FileCopyrightText: 2027 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Agent Kits are ordinary image selections; previews do not resolve remote content."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from terok_executor import ImageSet
from terok_util import GuestIdentity

from terok.lib.core import config
from terok.lib.core.projects import load_project
from terok.lib.domain.auth import _host_auth_builder
from terok.lib.integrations.executor import KIT_LABEL, AgentRoster, ExecutorConfigView
from terok.lib.integrations.sandbox import ImageInspection
from terok.lib.orchestration import image
from terok.lib.orchestration.task_runners import container, restart
from terok.lib.orchestration.task_runners.container import _agent_runner
from tests.test_utils import mock_git_config, project_env

_PROJECT = "image-selection"
_BASE = "fedora:44"
_GUEST = GuestIdentity("operator", "/home/operator", 1001, 1011)
_REPLACEMENT_KIT = """schemaVersion: '3'
kind: set
kits:
- ref: docker.io/example/codex:custom
"""


def test_project_image_selection_loads_without_reading_kits() -> None:
    """Reading a project does not resolve its agent definitions or remote artifacts."""
    yaml = f"project:\n  id: {_PROJECT}\nimage:\n  user: operator\n  agents: codex,custom\n"
    with (
        mock_git_config(),
        project_env(yaml, project_name=_PROJECT),
        patch.object(AgentRoster, "kit_paths", side_effect=AssertionError("resolved Kits")),
    ):
        project = load_project(_PROJECT)
        assert project.image_user == "operator"
        assert project.agents == "codex,custom"


@pytest.mark.parametrize("clear", [False, True])
def test_project_inherits_or_explicitly_clears_global_image_user(clear: bool) -> None:
    """A project null explicitly chooses the default account instead of inheriting."""
    yaml = f"project:\n  id: {_PROJECT}\n" + ("image:\n  user: null\n" if clear else "")
    with (
        mock_git_config(),
        project_env(yaml, project_name=_PROJECT),
        patch.object(ExecutorConfigView, "image_user", return_value="globaluser"),
    ):
        project = load_project(_PROJECT)
    assert project.image_user == (None if clear else "globaluser")


def test_one_builder_supplies_all_previews_and_l2_identity() -> None:
    """The project layer must neither reconstruct nor silently reset the builder's account."""
    yaml = f"project:\n  id: {_PROJECT}\nimage:\n  user: operator\n  agents: codex\n  user_snippet_inline: USER somebody\n"
    with (
        mock_git_config(),
        project_env(yaml, project_name=_PROJECT),
        patch.object(image, "ImageBuilder") as builder_type,
    ):
        builder = builder_type.return_value
        builder.guest = _GUEST
        builder.render_l0.return_value = "L0 preview"
        builder.render_cli.return_value = "L1 preview"
        project = load_project(_PROJECT)
        preview = image.ProjectImage(project)
        rendered = preview.rendered
        assert preview.builder is builder
        builder_type.assert_called_once_with(
            project.base_image, family=project.family, user="operator"
        )
        builder.render_cli.assert_called_once_with(agents="codex")
    l2 = rendered["L2.Dockerfile"]
    assert l2.index("USER somebody") < l2.index("# Snippets") < l2.rindex("USER root")
    assert f"id -u '{_GUEST.name}'" in l2
    assert f"= '{_GUEST.uid}'" in l2
    assert f"getent group '{_GUEST.gid}'" in l2
    assert f"ENV HOME={_GUEST.home}" in l2
    assert l2.rstrip().endswith(f"USER {_GUEST.name}")
    assert f'ai.terok.guest.home="{_GUEST.home}"' in l2


def test_agent_kit_build_requires_no_experimental_opt_in() -> None:
    """The normal agent selection reaches the executor and the project layer build."""
    with (
        mock_git_config(),
        project_env(
            f"project:\n  id: {_PROJECT}\nimage:\n  agents: codex\n", project_name=_PROJECT
        ),
        patch.object(config, "is_experimental", return_value=False),
        patch.object(
            image.ImageBuilder, "build_base", return_value=ImageSet(l0="L0", l1="L1")
        ) as build,
        patch.object(image, "build_project_image") as project_build,
    ):
        image.ProjectImage.load(_PROJECT).build()
    build.assert_called_once_with(agents=("codex",), rebuild=False, full_rebuild=False)
    assert project_build.call_args.kwargs["build_args"] == {"BASE_IMAGE": "L1"}


@pytest.mark.parametrize("labels", [{}, {KIT_LABEL: "{}"}])
def test_launch_uses_image_roster_without_kit_opt_in(labels: dict[str, str]) -> None:
    """Every image still passes input validation and supplies its immutable roster."""
    with (
        mock_git_config(),
        project_env(f"project:\n  id: {_PROJECT}\n", project_name=_PROJECT),
        patch.object(config, "is_experimental", return_value=False),
        patch.object(
            container,
            "require_image_input_protocol",
            return_value=ImageInspection("selected", labels),
        ) as protocol,
        patch.object(container.AgentRoster, "load") as roster,
    ):
        runtime = Mock()
        selected = container._preflight_launch_image(load_project(_PROJECT), runtime)
        protocol.assert_called_once_with(runtime.image.return_value)
        roster.return_value.for_image.assert_called_once_with(labels)
        assert selected == ("selected", roster.return_value.for_image.return_value)


def test_resume_refreshes_saved_kit_without_experimental_opt_in(tmp_path: Path) -> None:
    """A retained Kit keeps protocol and shield checks, not a separate Kit gate."""
    with (
        mock_git_config(),
        project_env(f"project:\n  id: {_PROJECT}\n", project_name=_PROJECT),
        patch.object(config, "is_experimental", return_value=False),
        patch.object(
            restart,
            "require_task_input_protocol",
            return_value=ImageInspection("saved", {KIT_LABEL: "{}"}),
        ) as protocol,
        patch.object(restart, "_validate_shield_bundle_version") as shield,
        patch.object(restart, "_refresh_shield_tiers") as tiers,
        patch.object(restart, "_refresh_clearance_mode") as clearance,
    ):
        project, runtime = load_project(_PROJECT), Mock()
        restart._refresh_before_resume(project, "container", tmp_path, runtime=runtime)
    protocol.assert_called_once_with(runtime.container.return_value)
    shield.assert_called_once_with("container")
    tiers.assert_called_once_with(project, "container", tmp_path)
    clearance.assert_called_once_with(project, "container")


def test_host_auth_uses_global_image_user() -> None:
    """The temporary login image follows the same global image account as host builds."""
    with (
        patch.object(ExecutorConfigView, "image_base_image", return_value=_BASE),
        patch.object(ExecutorConfigView, "image_user", return_value="operator"),
        patch("terok.lib.integrations.executor.ImageBuilder") as builder,
    ):
        assert _host_auth_builder() is builder.return_value
        builder.assert_called_once_with(_BASE, user="operator")


def test_user_kit_preview_does_not_fetch_registry_metadata(tmp_path: Path) -> None:
    """A global replacement keeps native integration and hashes content without fetching it."""
    from terok_executor.roster import loader

    replacement = tmp_path / "codex.yaml"
    replacement.write_text(_REPLACEMENT_KIT)
    with (
        mock_git_config(),
        project_env(
            f"project:\n  id: {_PROJECT}\nimage:\n  agents: codex\n", project_name=_PROJECT
        ),
        patch.object(loader, "_user_agents_dir", return_value=tmp_path),
        patch.object(AgentRoster, "shared", side_effect=AgentRoster.load),
        patch(
            "terok_executor.kits._registry._open_url",
            side_effect=AssertionError("preview fetched registry"),
        ) as network,
    ):
        preview = image.ProjectImage.load(_PROJECT)
        assert AgentRoster.shared().kit_paths(("codex",)) == (replacement,)
        assert "terok-native-provider" in preview.rendered["L1.cli.Dockerfile"]
        assert preview.context_hash
        assert preview.builder.guest.name == "agent"
        network.assert_not_called()


@pytest.mark.parametrize("entrypoint", ["image", "setup"])
def test_cli_build_factories_forward_global_image_user(entrypoint: str) -> None:
    """Explicit global image builds must not silently drop the account selection."""
    from terok.cli.commands.image import _cmd_build
    from terok.cli.commands.setup import _run_image_build

    with (
        patch.object(ExecutorConfigView, "image_base_image", return_value=_BASE),
        patch.object(ExecutorConfigView, "image_user", return_value="operator"),
        patch("terok.lib.api.agents.ImageBuilder") as builder,
    ):
        if entrypoint == "image":
            _cmd_build(
                project_name=None,
                base=None,
                agents="codex",
                family=None,
                rebuild=False,
                full_rebuild=False,
                sidecar=False,
            )
        else:
            assert _run_image_build(base=_BASE, family=None)
        builder.assert_called_once_with(_BASE, family=None, user="operator")


def test_invalid_image_config_is_a_build_error() -> None:
    """Executor account/Kit validation reaches project callers without a traceback."""
    with (
        mock_git_config(),
        project_env(f"project:\n  id: {_PROJECT}\n", project_name=_PROJECT),
        patch.object(image, "ImageBuilder") as builder,
    ):
        builder.return_value.build_base.side_effect = ValueError("invalid image account")
        with pytest.raises(SystemExit, match="invalid image account"):
            image.ProjectImage.load(_PROJECT).build()


@pytest.mark.parametrize("login", [True, False])
def test_cached_host_login_uses_selected_image_without_kit_opt_in(login: bool) -> None:
    """Container login and API-key storage do not add a gate to ordinary agent images."""
    from terok.lib.domain import auth

    builder = Mock()
    builder.l1_tag.return_value = "selected"
    with (
        patch.object(auth, "_host_auth_builder", return_value=builder),
        patch.object(auth, "image_exists", return_value=True),
        patch.object(
            auth, "load_auth_providers", return_value={"codex": Mock(supports_login=login)}
        ),
        patch("terok.lib.integrations.executor.ImageBuilder.image_agents", return_value={"codex"}),
        patch.object(config, "is_experimental", return_value=False),
    ):
        assert auth.find_host_auth_image("codex") == "selected"


def test_cached_project_login_validates_agent_without_kit_opt_in() -> None:
    """The CLI/TUI project-login resolver still requires the selected agent in the image."""
    from terok.lib.domain import auth

    with (
        mock_git_config(),
        project_env(f"project:\n  id: {_PROJECT}\n", project_name=_PROJECT),
        patch("terok.lib.core.images.require_agent_installed") as installed,
        patch.object(config, "is_experimental", return_value=False),
    ):
        assert auth.project_auth_image(_PROJECT, "codex") == f"{_PROJECT}:l2-cli"
    assert installed.call_args.args[0].name == _PROJECT
    assert installed.call_args.args[1] == "codex"
    assert installed.call_args.kwargs == {"noun": "Provider"}


def test_runner_uses_project_sandbox_without_kit_opt_in() -> None:
    """Ordinary agent runners retain the project-bound sandbox without an extra gate."""
    with (
        patch.object(container, "_sandbox") as sandbox,
        patch.object(container, "AgentRunner") as runner,
    ):
        project = Mock()
        assert _agent_runner(project) is runner.return_value
    sandbox.assert_called_once_with(project)
    runner.assert_called_once_with(sandbox=sandbox.return_value)
