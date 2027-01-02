# SPDX-FileCopyrightText: 2027 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""The two frontends describe the same effective storage and login defaults."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from terok.lib.core.projects import load_project
from terok.lib.domain import project_state
from tests.test_utils import mock_git_config, project_env

_PROJECT = "storage-summary"
_WORKSPACE_TARGET = "/workspace"


@pytest.mark.parametrize("scope", ["shared", "shared-login", "project"])
@pytest.mark.parametrize("isolation", ["shared", "sealed"])
def test_scope_and_isolation_are_reported_independently(
    tmp_path: Path, scope: str, isolation: str
) -> None:
    """A project-owned folder is shared by its tasks unless storage is sealed."""
    yaml = (
        f"project:\n  name: {_PROJECT}\n  isolation: {isolation}\ncredentials:\n  scope: {scope}\n"
    )
    host_profiles = tmp_path / "host-profiles"
    with (
        mock_git_config(),
        project_env(yaml, project_name=_PROJECT),
        patch(
            "terok.lib.orchestration.environment.sandbox_live_mounts_dir",
            return_value=host_profiles,
        ),
        patch.object(project_state, "exposed_credential_providers", return_value=frozenset()),
        patch.object(project_state, "PodmanRuntime", side_effect=AssertionError("queried runtime")),
    ):
        project = load_project(_PROJECT)
        rows = dict(project_state.project_execution_summary(project))
    assert ("project vault" in rows["Login"]) == (scope == "project")
    assert ("host-wide" in rows["Agent data"]) == (scope == "shared")
    if isolation == "sealed":
        assert "private writable copy" in rows["Agent data"]
        assert "at creation; no write-back" in rows["Agent data"]
        assert "private copy" in rows["Workspace"]
    else:
        assert "live read/write" in rows["Agent data"]
        assert "shared by tasks" in rows["Agent data"]
    expected_source = host_profiles if scope == "shared" else project.project_mounts_dir
    assert rows["Profile source"] == str(expected_source)
    assert not expected_source.exists()
    assert "stop/start, not recreation" in rows["Retention"]
    assert rows["Kit"] == "none"


def test_kit_exposed_logins_and_operator_binds_are_explicit_exceptions() -> None:
    """A sealed project still shows explicit live grants; exposure is never called vault scope."""
    yaml = f"""project:
  name: {_PROJECT}
  isolation: sealed
credentials:
  scope: shared-login
image:
  kit: codex
run:
  workspace: ./checkout
  volumes: [./reference:/reference:ro, ./cache:/cache:rw]
shared_dir: true
"""
    with (
        mock_git_config(),
        project_env(yaml, project_name=_PROJECT),
        patch.object(
            project_state, "exposed_credential_providers", return_value=frozenset({"codex"})
        ),
    ):
        project = load_project(_PROJECT)
        rows = project_state.project_execution_summary(project)
    values = dict(rows)
    assert values["Kit"] == "codex (experimental, next build)"
    assert "host-wide vault" in values["Login"]
    assert (
        values["Exposed login opt-ins"]
        == "codex: file logins follow agent-data scope, not vault scope"
    )
    assert f"./checkout -> {_WORKSPACE_TARGET}" in values["Workspace"]
    assert "live read/write operator bind" in values["Workspace"]
    assert "not deleted" in values["Workspace"]
    assert "do not guarantee Kit persistence" in values["Kit storage"]
    assert "Project share" not in values
    binds = [value for label, value in rows if label == "Operator bind"]
    assert len(binds) == 2
    assert "./reference:/reference:ro" in binds[0]
    assert "./cache:/cache:rw" in binds[1]
    assert all("live exception" in value for value in binds)


def test_unsealed_project_share_reports_who_can_write() -> None:
    """The project share is not mistaken for task-private storage."""
    yaml = f"project:\n  name: {_PROJECT}\nshared_dir: true\n"
    with mock_git_config(), project_env(yaml, project_name=_PROJECT):
        rows = dict(project_state.project_execution_summary(load_project(_PROJECT)))
    assert "live read/write among this project's tasks" in rows["Project share"]


def test_cli_resolved_shows_summary_without_an_agent_override(capsys) -> None:
    """The existing config command still explains defaults when no agent keys are set."""
    from terok.cli.commands.info import _cmd_config_resolved

    with (
        mock_git_config(),
        project_env(f"project:\n  name: {_PROJECT}\n", project_name=_PROJECT),
        patch(
            "terok.lib.orchestration.agent_config.build_agent_config_stack",
            return_value=Mock(scopes=[], resolve=Mock(return_value={})),
        ),
    ):
        _cmd_config_resolved(_PROJECT)
    output = capsys.readouterr().out
    assert "new tasks; retained bindings may differ" in output
    assert "Login: host-wide vault via broker" in output
    assert "No agent config defined" in output


@pytest.mark.parametrize("loading", [False, True])
def test_tui_project_details_show_the_same_summary(loading: bool) -> None:
    """Both TUI states display the config-only facts without waiting for image inspection."""
    from terok.tui.widgets.project_state import render_project_details, render_project_loading

    with (
        mock_git_config(),
        project_env(f"project:\n  name: {_PROJECT}\n", project_name=_PROJECT),
    ):
        project = load_project(_PROJECT)
        result = render_project_loading(project) if loading else render_project_details(project, {})
        for label, value in project_state.project_execution_summary(project):
            assert f"{label}: {value}" in result.plain
        assert "retained bindings may differ" in result.plain


@pytest.mark.asyncio
async def test_long_project_details_remain_scrollable() -> None:
    """The extra storage detail must not displace infrastructure state into clipped text."""
    from textual.app import App, ComposeResult

    from terok.tui.widgets.project_state import ProjectState

    class SummaryApp(App):
        """Display one narrow project panel, as on a small terminal."""

        CSS = "ProjectState { width: 40; height: 8; }"

        def compose(self) -> ComposeResult:
            """Mount only the widget under test."""
            yield ProjectState()

    with (
        mock_git_config(),
        project_env(f"project:\n  name: {_PROJECT}\n", project_name=_PROJECT),
    ):
        project = load_project(_PROJECT)
        app = SummaryApp()
        async with app.run_test(size=(50, 12)) as pilot:
            widget = app.query_one(ProjectState)
            widget.set_state(project, {})
            await pilot.pause()
            assert widget.max_scroll_y > 0
            widget.scroll_end(animate=False)
            await pilot.pause()
            assert widget.scroll_y > 0
