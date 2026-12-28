# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Circuit commands: start, watch and rewire a project's own network."""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

from ._completers import complete_project_names as _complete_project_names, set_completer

if TYPE_CHECKING:
    from types import ModuleType

    from ...lib.api.circuit import CircuitStatus

_VERBS = {
    "up": "Start the circuit, or apply an edited recipe to a running one",
    "down": "Remove the service containers and drop live changes; volumes stay",
    "status": "Show members and rules",
    "open": "Permit one connection now, until the circuit goes down",
    "cut": "Refuse one connection now, ending what it carries",
    "freeze": "Refuse every connection between members without stopping anything",
    "thaw": "Permit connections again after a freeze",
    "reset": "Restart the services with empty volumes",
    "commands": "Print the podman commands that make the circuit without terok",
}


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``circuit`` subcommand group."""
    p_circuit = subparsers.add_parser("circuit", help="Run a project's own network of services")
    circuit_sub = p_circuit.add_subparsers(dest="circuit_cmd", required=True)
    for verb, summary in _VERBS.items():
        p_verb = circuit_sub.add_parser(verb, help=summary, description=summary)
        set_completer(
            p_verb.add_argument("project_name", help="Project the circuit belongs to"),
            _complete_project_names,
        )
        if verb in {"open", "cut"}:
            p_verb.add_argument("rule", help="The connection, e.g. 'web -> db:5432'")


def dispatch(args: argparse.Namespace) -> bool:
    """Handle circuit commands.  Returns True if handled."""
    if args.cmd != "circuit":
        return False
    from ...lib.api import circuit as api

    try:
        _run(api, args)
    except (api.CircuitError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    return True


def _run(api: ModuleType, args: argparse.Namespace) -> None:
    """Carry out one verb and say what came of it."""
    project = args.project_name
    match args.circuit_cmd:
        case "up":
            _print_status(api.circuit_up(project))
        case "down":
            api.circuit_down(project)
            print("Circuit is down.")
        case "status":
            _print_status(api.circuit_status(project))
        case "open":
            api.circuit_open(project, args.rule)
            print(f"Open: {args.rule}")
        case "cut":
            api.circuit_cut(project, args.rule)
            print(f"Cut: {args.rule}")
        case "freeze":
            api.circuit_freeze(project)
            print(f"Frozen. Thaw with: terok circuit thaw {project}")
        case "thaw":
            api.circuit_freeze(project, frozen=False)
            print("Connections are permitted again.")
        case "reset":
            _print_status(api.circuit_reset(project))
        case "commands":
            print("\n".join(api.circuit_commands(project)))


def _print_status(status: CircuitStatus) -> None:
    """Print members and rules, marking what was changed live."""
    state = "frozen" if status.up and status.frozen else "up" if status.up else "down"
    print(f"Circuit: {state}" + (f"  ({status.subnet})" if status.subnet else ""))
    for member in status.services:
        running = "running" if member.running else "stopped"
        print(f"  {member.name:<16} {member.address or '-':<15} {running}")
    for task in status.tasks:
        print(f"  {task}  (task)")
    if status.inside or status.cut:
        print("Inside:")
    for rule in status.inside:
        print(f"  {rule}" + ("  (opened live)" if rule in status.opened else ""))
    for rule in status.cut:
        print(f"  {rule}  (cut live)")
    if status.leaving:
        print("Leaving:")
    for rule in status.leaving:
        print(f"  {rule}")
