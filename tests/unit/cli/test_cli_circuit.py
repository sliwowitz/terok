# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the ``terok circuit`` commands."""

from __future__ import annotations

import argparse
from unittest.mock import patch

import pytest

from terok.cli.commands import circuit as cli
from terok.lib.api.circuit import CircuitError, CircuitStatus, MemberStatus
from terok.lib.core.circuit import Rule

_API = "terok.lib.api.circuit"
_RULE = "web -> db:5432"


def _run(*argv: str) -> None:
    parser = argparse.ArgumentParser()
    cli.register(parser.add_subparsers(dest="cmd"))
    assert cli.dispatch(parser.parse_args(["circuit", *argv]))


def test_status_marks_live_changes(capsys: pytest.CaptureFixture[str]) -> None:
    """The operator sees what differs from the recipe."""
    opened, cut = Rule.parse("tasks -> db:5432"), Rule.parse(_RULE)
    status = CircuitStatus(
        up=True,
        frozen=True,
        subnet="10.203.0.0/24",
        services=(MemberStatus("db", "10.203.0.10", True),),
        tasks=("demo-cli-1",),
        inside=(opened,),
        opened=(opened,),
        cut=(cut,),
        leaving=(),
    )
    with patch(f"{_API}.circuit_status", return_value=status):
        _run("status", "demo")
    out = capsys.readouterr().out
    for line in ("Circuit: frozen", "running", "demo-cli-1  (task)", "(opened live)", "(cut live)"):
        assert line in out


@pytest.mark.parametrize(
    ("argv", "target", "args", "kwargs"),
    [
        (["down", "demo"], "circuit_down", ("demo",), {}),
        (["open", "demo", _RULE], "circuit_open", ("demo", _RULE), {}),
        (["cut", "demo", _RULE], "circuit_cut", ("demo", _RULE), {}),
        (["freeze", "demo"], "circuit_freeze", ("demo",), {}),
        (["thaw", "demo"], "circuit_freeze", ("demo",), {"frozen": False}),
    ],
)
def test_verbs_reach_the_library(
    argv: list[str], target: str, args: tuple[str, ...], kwargs: dict[str, bool]
) -> None:
    """Each verb calls its one operation."""
    with patch(f"{_API}.{target}") as call:
        _run(*argv)
    call.assert_called_once_with(*args, **kwargs)


def test_commands_are_ready_for_a_shell(capsys: pytest.CaptureFixture[str]) -> None:
    """One command to a line, and nothing else."""
    with patch(f"{_API}.circuit_commands", return_value=("podman a", "podman b")):
        _run("commands", "demo")
    assert capsys.readouterr().out == "podman a\npodman b\n"


@pytest.mark.parametrize("error", [CircuitError("it is down"), ValueError("it is down")])
def test_errors_end_the_command_plainly(error: Exception) -> None:
    """The operator gets the message, not a traceback."""
    with patch(f"{_API}.circuit_up", side_effect=error), pytest.raises(SystemExit, match="is down"):
        _run("up", "demo")
