# SPDX-FileCopyrightText: 2027 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Project image selection is pure until building, and Kit execution stays opt-in."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from terok_util import GuestIdentity

from terok.lib.core import config
from terok.lib.core.projects import load_project
from terok.lib.domain.auth import _host_auth_builder
from terok.lib.integrations.executor import KIT_LABEL, ExecutorConfigView
from terok.lib.integrations.sandbox import ImageInspection
from terok.lib.orchestration import image
from terok.lib.orchestration.task_runners import container, restart
from terok.lib.orchestration.task_runners.container import _agent_runner
from tests.test_utils import mock_git_config, project_env

_PROJECT = "image-selection"
_BASE = "fedora:44"
_GLOBAL_KIT = "~/kits/global.yaml"
_GUEST = GuestIdentity("operator", "/home/operator", 1001, 1011)


def test_project_image_selection_loads_without_reading_kit() -> None:
    """Reading a project is allowed while experimental is off and the file is absent."""
    yaml = f"project:\n  id: {_PROJECT}\nimage:\n  user: operator\n  kit: kits/work.yaml\n"
    with mock_git_config(), project_env(yaml, project_name=_PROJECT):
        project = load_project(_PROJECT)
        assert project.image_user == "operator"
        assert project.image_kit == str(project.root / "kits" / "work.yaml")
        assert not Path(project.image_kit).exists()


@pytest.mark.parametrize("clear", [False, True])
def test_project_inherits_or_explicitly_clears_global_image_choices(clear: bool) -> None:
    """A project null is an explicit native/base-default choice, not a missing value."""
    yaml = f"project:\n  id: {_PROJECT}\n" + (
        "image:\n  user: null\n  kit: null\n" if clear else ""
    )
    with (
        mock_git_config(),
        project_env(yaml, project_name=_PROJECT),
        patch.object(ExecutorConfigView, "image_user", return_value="globaluser"),
        patch.object(ExecutorConfigView, "image_kit", return_value=_GLOBAL_KIT),
    ):
        project = load_project(_PROJECT)
    assert project.image_user == (None if clear else "globaluser")
    assert project.image_kit == (None if clear else _GLOBAL_KIT)


def test_one_builder_supplies_all_previews_and_l2_identity() -> None:
    """The project layer must neither reconstruct nor silently reset the builder's account."""
    yaml = f"project:\n  id: {_PROJECT}\nimage:\n  user: operator\n  agents: codex\n  user_snippet_inline: USER somebody\n"
    with (
        mock_git_config(),
        project_env(yaml, project_name=_PROJECT),
        patch.object(image, "ImageBuilder") as builder_type,
        patch.object(image, "is_experimental", return_value=False),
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
            project.base_image,
            family=project.family,
            user="operator",
            kit=None,
            experimental=False,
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


def test_build_requires_opt_in_before_calling_executor() -> None:
    """A configured Kit cannot trigger network/build work just because the image is cached."""
    with (
        mock_git_config(),
        project_env(f"project:\n  id: {_PROJECT}\nimage:\n  kit: codex\n", project_name=_PROJECT),
        patch.object(config, "is_experimental", return_value=False),
        patch.object(image, "ImageBuilder") as builder,
    ):
        with pytest.raises(SystemExit, match="Kit image builds requires the experimental"):
            image.ProjectImage.load(_PROJECT).build()
        builder.assert_not_called()


@pytest.mark.parametrize("configured, labels", [("codex", {}), (None, {KIT_LABEL: "{}"})])
def test_launch_gates_configuration_and_already_built_kit(configured, labels) -> None:
    """Removing the config choice does not turn an existing Kit image into a native image."""
    with (
        mock_git_config(),
        project_env(f"project:\n  id: {_PROJECT}\n", project_name=_PROJECT),
        patch.object(config, "is_experimental", return_value=False),
        patch.object(
            container,
            "require_image_input_protocol",
            return_value=ImageInspection("selected", labels),
        ),
        patch.object(container.AgentRoster, "load") as roster,
    ):
        project = load_project(_PROJECT).model_copy(update={"image_kit": configured})
        with pytest.raises(SystemExit, match="Kit task execution requires the experimental"):
            container._preflight_launch_image(project, Mock())
        roster.assert_not_called()


def test_resume_holds_saved_kit_to_current_opt_in(tmp_path: Path) -> None:
    """Refuse a retained Kit before refreshing or restarting any task resources."""
    with (
        mock_git_config(),
        project_env(f"project:\n  id: {_PROJECT}\n", project_name=_PROJECT),
        patch.object(config, "is_experimental", return_value=False),
        patch.object(
            restart,
            "require_task_input_protocol",
            return_value=ImageInspection("saved", {KIT_LABEL: "{}"}),
        ),
        patch.object(restart, "_validate_shield_bundle_version") as shield,
    ):
        with pytest.raises(SystemExit, match="Kit task execution"):
            restart._refresh_before_resume(
                load_project(_PROJECT), "container", tmp_path, runtime=Mock()
            )
        shield.assert_not_called()


def test_host_auth_uses_global_user_kit_and_opt_in() -> None:
    """The temporary login image follows the same global image choices as host builds."""
    with (
        patch.object(ExecutorConfigView, "image_base_image", return_value=_BASE),
        patch.object(ExecutorConfigView, "image_user", return_value="operator"),
        patch.object(ExecutorConfigView, "image_kit", return_value=_GLOBAL_KIT),
        patch.object(config, "is_experimental", return_value=True),
        patch("terok.lib.integrations.executor.ImageBuilder") as builder,
    ):
        assert _host_auth_builder() is builder.return_value
        builder.assert_called_once_with(_BASE, user="operator", kit=_GLOBAL_KIT, experimental=True)


def test_kit_preview_does_not_fetch_registry_metadata() -> None:
    """The preview/hash path describes a Kit choice without resolving remote artifacts."""
    with (
        mock_git_config(),
        project_env(
            f"project:\n  id: {_PROJECT}\nimage:\n  kit: codex\n  agents: codex\n",
            project_name=_PROJECT,
        ),
        patch(
            "terok_executor.kits._registry._open_url",
            side_effect=AssertionError("preview fetched registry"),
        ) as network,
    ):
        preview = image.ProjectImage.load(_PROJECT)
        assert preview.rendered["L1.cli.Dockerfile"]
        assert preview.context_hash
        assert preview.builder.guest.name == "agent"
        network.assert_not_called()


@pytest.mark.parametrize("entrypoint", ["image", "setup"])
def test_cli_build_factories_forward_global_image_choices(entrypoint: str) -> None:
    """Explicit global image builds must not silently drop the new config fields."""
    from terok.cli.commands.image import _cmd_build
    from terok.cli.commands.setup import _run_image_build

    with (
        patch.object(ExecutorConfigView, "image_base_image", return_value=_BASE),
        patch.object(ExecutorConfigView, "image_user", return_value=None),
        patch.object(ExecutorConfigView, "image_kit", return_value="codex"),
        patch.object(config, "is_experimental", return_value=True),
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
        builder.assert_called_once_with(
            _BASE, family=None, user=None, kit="codex", experimental=True
        )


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


@pytest.mark.parametrize(
    "kit,labels,login,refused",
    [
        ("codex", {}, True, True),
        (None, {KIT_LABEL: "{}"}, True, True),
        (None, {}, True, False),
        ("codex", {KIT_LABEL: "{}"}, False, False),
    ],
)
def test_cached_host_login_gates_kits_but_not_native_or_api_key(
    kit, labels, login, refused
) -> None:
    """Image reuse is not an opt-in bypass; API-key storage never starts a container."""
    from terok.lib.domain import auth

    builder = Mock(kit=kit)
    builder.l1_tag.return_value = "selected"
    with (
        patch.object(auth, "_host_auth_builder", return_value=builder),
        patch.object(auth, "image_exists", return_value=True),
        patch.object(
            auth, "load_auth_providers", return_value={"codex": Mock(supports_login=login)}
        ),
        patch("terok.lib.integrations.executor.ImageBuilder.image_agents", return_value={"codex"}),
        patch.object(auth, "PodmanRuntime") as runtime,
        patch.object(config, "is_experimental", return_value=False),
    ):
        runtime.return_value.image.return_value.labels.return_value = labels
        if refused:
            with pytest.raises(SystemExit, match="Kit login images"):
                auth.find_host_auth_image("codex")
        else:
            assert auth.find_host_auth_image("codex") == "selected"


def test_cached_project_login_gates_label_after_config_cleared() -> None:
    """The same resolver protects CLI and TUI project-login images."""
    from terok.lib.domain import auth

    with (
        mock_git_config(),
        project_env(f"project:\n  id: {_PROJECT}\n", project_name=_PROJECT),
        patch("terok.lib.core.images.require_agent_installed"),
        patch.object(auth, "PodmanRuntime") as runtime,
        patch.object(config, "is_experimental", return_value=False),
    ):
        runtime.return_value.image.return_value.labels.return_value = {KIT_LABEL: "{}"}
        with pytest.raises(SystemExit, match="Kit login images"):
            auth.project_auth_image(_PROJECT, "codex")


def test_runner_receives_command_line_experimental_opt_in() -> None:
    """Executor preflight must not lose terok's in-memory --experimental override."""
    with (
        patch.object(container, "_sandbox") as sandbox,
        patch.object(container, "AgentRunner") as runner,
        patch.object(container, "is_experimental", return_value=True),
    ):
        assert _agent_runner(Mock()) is runner.return_value
    runner.assert_called_once_with(sandbox=sandbox.return_value, experimental=True)
