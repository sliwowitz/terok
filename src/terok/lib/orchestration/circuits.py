# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Run a project's circuit: its network, firewall and service containers.

The recipe and the ruleset come from
[`terok.lib.core.circuit`][terok.lib.core.circuit]; this module puts them into
effect with Podman.

Where the rules live matters.  A rootless Podman bridge sits in a network
namespace of its own, so the host's firewall never sees a circuit's addresses.
Podman 5 and later delete that namespace, rules included, as soon as no
container uses it.  Each circuit therefore has a *keeper*: a pod whose only
container is Podman's idle one.  It has no rights on the circuit and exists so
that the namespace, and with it the rules, stays.  The order is always the
same: network, keeper, rules, a check that the kernel holds them, and only
then the services.

Service containers are disposable (``--rm``).  A stopped one is gone instead
of waiting for a ``podman start`` that would bypass that order; what it must
keep belongs in a volume.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess  # noqa: S404 - drives podman with argv built here  # nosec B404
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from terok_util import require_host_tool

from ..core.circuit import (
    TASKS,
    CircuitError,
    CircuitState,
    Rule,
    circuits_dir,
    pick_subnet,
    ruleset,
)
from ..core.config import circuits_supported, get_shield_disable_firewall_no_protection
from ..core.projects import load_project

if TYPE_CHECKING:
    from ..core.circuit import Circuit, Service
    from ..core.project_model import ProjectConfig

MIN_PODMAN = (5, 6)
"""Oldest Podman a circuit runs on.  The only place this is decided."""

_CIRCUIT_LABEL = "terok.circuit"
_RECIPE_LABEL = "terok.circuit.recipe"
_READY_TIMEOUT_S = 60.0
_READY_POLL_S = 0.5
_LOG_TAIL_LINES = 15
_STOP_GRACE_S = 10

_PROBE = "import socket,sys\nsocket.create_connection((sys.argv[1], int(sys.argv[2])), 1).close()\n"
"""Run in the circuit's namespace to see whether a service answers yet."""


@dataclass(frozen=True)
class MemberStatus:
    """One member as [`circuit_status`][terok.lib.orchestration.circuits.circuit_status] found it."""

    name: str
    address: str
    running: bool


@dataclass(frozen=True)
class CircuitStatus:
    """What a circuit looks like now."""

    up: bool
    frozen: bool
    subnet: str
    services: tuple[MemberStatus, ...]
    tasks: tuple[str, ...]
    inside: tuple[Rule, ...]
    opened: tuple[Rule, ...]
    cut: tuple[Rule, ...]
    leaving: tuple[Rule, ...]


# ── Operator verbs ──────────────────────────────────────


def circuit_up(project_name: str) -> CircuitStatus:
    """Start the circuit, or bring a running one in line with its recipe."""
    circuit = _recipe(load_project(project_name))
    _require_modern_podman()
    state = CircuitState.load(project_name)
    if state is None or not _network_exists(state):
        # Addresses are only spoken for while the network stands.
        state = CircuitState(project_name, circuit.subnet or pick_subnet(_subnets_in_use()))
    elif circuit.subnet not in {None, state.subnet}:
        raise CircuitError(
            f"the circuit was started on {state.subnet}, the recipe now says {circuit.subnet}. "
            f"Delete the project's tasks, then run: terok circuit down {project_name}"
        )
    state = state.with_services(service.name for service in circuit.services)
    # A change made live to a member the recipe has since dropped means nothing.
    members = {TASKS, *state.addresses}
    state = replace(
        state,
        opened=tuple(r for r in state.opened if {r.source, r.target} <= members),
        cut=tuple(r for r in state.cut if r in circuit.inside),
    )
    state.save()
    _ensure_network(state)
    _ensure_keeper(state)
    _load_rules(circuit, state)
    _start_services(circuit, state)
    _require_rules(state)
    return circuit_status(project_name)


def circuit_down(project_name: str) -> None:
    """Stop the services and forget live changes; volumes stay."""
    state = _started(project_name)
    if tasks := _tasks_on(state):
        raise CircuitError(
            f"tasks are still running on the circuit: {', '.join(tasks)}. Stop them first"
        )
    _stop_services(state)
    _drop_rules(state)
    _podman("pod", "rm", "--force", "--ignore", _pod(state))
    # A stopped task keeps its network, and forcing the removal would delete
    # the task's container.  Then the network simply stays for the next start.
    _podman("network", "rm", state.network, check=False)
    replace(state, opened=(), cut=(), frozen=False).save()


def circuit_remove(project_name: str) -> bool:
    """Remove everything the circuit left on this host, its volumes included.

    For a project that is being deleted.  Returns whether there was a circuit.
    """
    state = CircuitState.load(project_name)
    if state is None:
        return False
    circuit_down(project_name)
    _remove_volumes(state)
    shutil.rmtree(_log_path(state, "").parent, ignore_errors=True)
    state.forget()
    return True


def circuit_reset(project_name: str) -> CircuitStatus:
    """Start the services again with empty volumes; tasks and rules stay."""
    circuit = _recipe(load_project(project_name))
    state = _started(project_name)
    _require_rules(state)
    _stop_services(state)
    _remove_volumes(state)
    _start_services(circuit, state)
    return circuit_status(project_name)


def circuit_open(project_name: str, rule: str) -> tuple[Rule, ...]:
    """Permit *rule* now, until the circuit goes down; return the rules in force."""
    return _change_rules(project_name, lambda circuit, state: state.open(circuit, Rule.parse(rule)))


def circuit_cut(project_name: str, rule: str) -> tuple[Rule, ...]:
    """Refuse *rule* now, ending what it carries; return the rules in force."""
    return _change_rules(
        project_name, lambda circuit, state: state.close(circuit, Rule.parse(rule))
    )


def circuit_freeze(project_name: str, *, frozen: bool = True) -> None:
    """Stop all traffic on the circuit, or let it run again; nothing is restarted."""
    _change_rules(project_name, lambda _circuit, state: replace(state, frozen=frozen))


def circuit_status(project_name: str) -> CircuitStatus:
    """Report the circuit's members and rules."""
    circuit = _recipe(load_project(project_name))
    state = CircuitState.load(project_name)
    if state is None:
        return CircuitStatus(
            up=False,
            frozen=False,
            subnet=circuit.subnet or "",
            services=tuple(MemberStatus(s.name, "", False) for s in circuit.services),
            tasks=(),
            inside=circuit.inside,
            opened=(),
            cut=(),
            leaving=circuit.leaving,
        )
    running = _running_services(state)
    return CircuitStatus(
        up=_rules_loaded(state),
        frozen=state.frozen,
        subnet=state.subnet,
        services=tuple(
            MemberStatus(s.name, state.addresses.get(s.name, ""), s.name in running)
            for s in circuit.services
        ),
        tasks=tuple(_tasks_on(state)),
        inside=state.effective_inside(circuit),
        opened=state.opened,
        cut=state.cut,
        leaving=circuit.leaving,
    )


# ── Task launches ───────────────────────────────────────


def task_circuit_args(project: ProjectConfig, extra_args: list[str]) -> list[str]:
    """The extra ``podman run`` flags of a task on the project's circuit; empty without one.

    Refuses the launch when the task would run beside the circuit instead of
    on it, or when its rules are not in the kernel.
    """
    if project.circuit is None:
        return []
    if any(arg.startswith(("-p", "-P", "--publish")) for arg in extra_args):
        refuse_published_port()
    state = require_circuit(project)
    return [
        flag
        for name, address in state.addresses.items()
        for flag in ("--add-host", f"{name}:{address}")
    ]


def refuse_published_port() -> NoReturn:
    """Say why a task on a circuit cannot offer a port on the host."""
    raise CircuitError("a task on a circuit cannot publish a port yet; use a CLI task")


def require_circuit(project: ProjectConfig) -> CircuitState:
    """The state of *project*'s running circuit; ``CircuitError`` when a task cannot join it."""
    if not circuits_supported():
        raise CircuitError(
            "the installed terok-sandbox and terok-shield cannot put a task on a circuit; "
            "update terok"
        )
    for blocked, reason in (
        (get_shield_disable_firewall_no_protection(), "the shield is disabled in config.yml"),
        (project.services_mode != "socket", "services.mode must be 'socket'"),
        (project.runtime == "krun", "run.runtime 'krun' has its own network"),
    ):
        if blocked:
            raise CircuitError(f"a task cannot join the project's circuit: {reason}")
    state = CircuitState.load(project.name)
    if state is None or not _rules_loaded(state):
        raise CircuitError(f"the project's circuit is down. Run: terok circuit up {project.name}")
    return state


# ── Podman ──────────────────────────────────────────────


def _podman(
    *args: str, stdin: str | None = None, check: bool = True, timeout: float = 120.0
) -> subprocess.CompletedProcess[str]:
    """Run podman; a failure becomes a ``CircuitError`` with what podman said."""
    try:
        done = subprocess.run(  # noqa: S603 - argv is fixed verbs plus validated names  # nosec B603 B607
            ["podman", *args],
            executable=require_host_tool("podman"),
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CircuitError("podman not found; please install podman") from exc
    except subprocess.TimeoutExpired as exc:
        raise CircuitError(f"podman {args[0]} did not finish in {timeout:.0f} s") from exc
    if check and done.returncode != 0:
        raise CircuitError(f"podman {' '.join(args[:2])} failed: {done.stderr.strip()}")
    return done


def _in_namespace(*command: str, stdin: str | None = None, check: bool = True) -> str | None:
    """Run *command* where the circuit's bridge lives; ``None`` when it fails unchecked."""
    done = _podman("unshare", "--rootless-netns", *command, stdin=stdin, check=check)
    return done.stdout if done.returncode == 0 else None


def _require_modern_podman() -> None:
    """Refuse a Podman older than ``MIN_PODMAN``."""
    text = _podman("version", "--format", "{{.Client.Version}}").stdout.strip()
    try:
        found = tuple(int(part) for part in text.split("-")[0].split(".")[:2])
    except ValueError as exc:
        raise CircuitError(f"cannot read the podman version {text!r}") from exc
    if found < MIN_PODMAN:
        wanted = ".".join(map(str, MIN_PODMAN))
        raise CircuitError(
            f"circuits need podman {wanted} or newer, and this host has {text}. "
            "Projects without a circuit work as before"
        )


def _subnets_in_use() -> list[str]:
    """Every subnet Podman has given to a network."""
    networks = json.loads(_podman("network", "ls", "--format", "json").stdout or "[]")
    return [subnet["subnet"] for network in networks for subnet in network.get("subnets") or ()]


def _pod(state: CircuitState) -> str:
    return f"{state.network}._keeper"  # no service name holds an underscore


def _owned(state: CircuitState, name: str) -> str:
    """Podman name of the circuit's service or volume *name*.

    Neither holds a dot, so two projects can never come to the same name.
    """
    return f"{state.network}.{name}"


def _label(state: CircuitState) -> str:
    return f"{_CIRCUIT_LABEL}={state.project}"


def _network_exists(state: CircuitState) -> bool:
    return _podman("network", "exists", state.network, check=False).returncode == 0


def _ensure_network(state: CircuitState) -> None:
    """Create the circuit's network unless it is there."""
    if _network_exists(state):
        return
    _podman(
        *("network", "create", "--driver", "bridge", "--interface-name", state.bridge),
        *("--subnet", state.subnet, "--gateway", state.gateway, "--ip-range", state.task_range),
        *("--label", _label(state), state.network),
    )


def _ensure_keeper(state: CircuitState) -> None:
    """Start the idle container that keeps the network namespace alive."""
    if _podman("pod", "exists", _pod(state), check=False).returncode != 0:
        _podman(
            *("pod", "create", "--name", _pod(state), "--label", _label(state)),
            *("--network", state.network, "--ip", state.keeper),
        )
    _podman("pod", "start", _pod(state))


# ── Rules ───────────────────────────────────────────────


def _load_rules(circuit: Circuit, state: CircuitState) -> None:
    """Swap the whole ruleset in one transaction and check that the kernel holds it."""
    _in_namespace(require_host_tool("nft"), "-f", "-", stdin=ruleset(circuit, state))
    _require_rules(state)


def _drop_rules(state: CircuitState) -> None:
    """Remove the circuit's tables; another circuit may keep the namespace alive."""
    script = "".join(
        f"table {family} {state.table}\ndelete table {family} {state.table}\n"
        for family in ("bridge", "inet")
    )
    _in_namespace(require_host_tool("nft"), "-f", "-", stdin=script)


def _rules_loaded(state: CircuitState) -> bool:
    """Whether both of the circuit's tables are in the kernel.

    A namespace that is gone reads as "no": ``podman unshare`` makes a fresh,
    empty one to look into.
    """
    tables = _in_namespace(require_host_tool("nft"), "list", "tables", check=False)
    held = set((tables or "").splitlines())
    return {f"table {family} {state.table}" for family in ("bridge", "inet")} <= held


def _require_rules(state: CircuitState) -> None:
    """Raise unless the rules are in force; services found running without them are stopped."""
    if _rules_loaded(state):
        return
    problem = "the circuit is down"
    if running := _running_services(state):
        _stop(state, *running)
        problem = "the circuit's firewall rules were missing, so its services were stopped"
    raise CircuitError(f"{problem}. Run: terok circuit up {state.project}")


def _change_rules(
    project_name: str, change: Callable[[Circuit, CircuitState], CircuitState]
) -> tuple[Rule, ...]:
    """Apply *change* to a running circuit; it is remembered only once the kernel has it."""
    circuit = _recipe(load_project(project_name))
    state = _started(project_name)
    _require_rules(state)
    changed = change(circuit, state)
    _load_rules(circuit, changed)
    changed.save()
    return changed.effective_inside(circuit)


# ── Services ────────────────────────────────────────────


def _recipe_mark(service: Service, state: CircuitState) -> str:
    """Fingerprint of everything a service container was created from."""
    parts = (service.image, service.command, sorted(service.env.items()), service.volumes)
    return hashlib.sha256(repr((parts, sorted(state.addresses.items()))).encode()).hexdigest()[:16]


def _running_services(state: CircuitState) -> dict[str, str]:
    """Recipe fingerprint by service, for the service containers running now."""
    listed = json.loads(
        _podman("ps", "--filter", f"label={_RECIPE_LABEL}", "--format", "json").stdout or "[]"
    )
    prefix = _owned(state, "")
    return {
        entry["Names"][0].removeprefix(prefix): entry["Labels"][_RECIPE_LABEL]
        for entry in listed
        if entry["Labels"].get(_CIRCUIT_LABEL) == state.project
    }


def _tasks_on(state: CircuitState) -> list[str]:
    """Running containers on the circuit that are not the circuit's own."""
    listed = json.loads(
        _podman("ps", "--filter", f"network={state.network}", "--format", "json").stdout or "[]"
    )
    own = _owned(state, "")
    return sorted(
        entry["Names"][0]
        for entry in listed
        if not entry.get("IsInfra") and not entry["Names"][0].startswith(own)
    )


def _start_services(circuit: Circuit, state: CircuitState) -> None:
    """Start, in recipe order, every service that is not running as the recipe says."""
    running = _running_services(state)
    _stop(state, *(running.keys() - {service.name for service in circuit.services}))
    for service in circuit.services:
        mark = _recipe_mark(service, state)
        if running.get(service.name) != mark:
            if service.name in running:
                _stop(state, service.name)
            _start(service, state, mark)
        # The next service may need this one, so wait until it answers on
        # every port another member is meant to use.
        for port in sorted({r.port for r in circuit.inside if r.target == service.name}):
            _wait_for(service, state, port)


def _start(service: Service, state: CircuitState, mark: str) -> None:
    """Run one service container."""
    log = _log_path(state, service.name)
    log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    log.unlink(missing_ok=True)
    volumes = [(_owned(state, volume), path) for volume, path in service.volumes]
    for volume, _path in volumes:
        _podman("volume", "create", "--ignore", "--label", _label(state), volume)
    hosts = (f"{name}:{address}" for name, address in state.addresses.items())
    _podman(
        *("run", "--detach", "--rm", "--replace", "--name", _owned(state, service.name)),
        *("--hostname", service.name, "--label", _label(state)),
        *("--label", f"{_RECIPE_LABEL}={mark}"),
        *("--network", state.network, "--ip", state.addresses[service.name]),
        *("--mac-address", state.mac(service.name)),
        *("--cap-drop", "NET_ADMIN,NET_RAW", "--security-opt", "no-new-privileges"),
        *("--log-driver", "k8s-file", "--log-opt", f"path={log}"),
        *(flag for host in hosts for flag in ("--add-host", host)),
        *(flag for name, value in service.env.items() for flag in ("--env", f"{name}={value}")),
        *(flag for volume, path in volumes for flag in ("--volume", f"{volume}:{path}")),
        service.image,
        *service.command,
        timeout=900.0,  # the first run downloads the image
    )


def _remove_volumes(state: CircuitState) -> None:
    """Delete the volumes of the circuit's services."""
    listed = _podman("volume", "ls", "--quiet", "--filter", f"label={_label(state)}")
    if volumes := listed.stdout.split():
        _podman("volume", "rm", *volumes)


def _wait_for(service: Service, state: CircuitState, port: int) -> None:
    """Wait until *service* accepts connections on *port*."""
    address = state.addresses[service.name]
    deadline = time.monotonic() + _READY_TIMEOUT_S
    while (
        _in_namespace(sys.executable, "-I", "-c", _PROBE, address, str(port), check=False) is None
    ):
        gone = service.name not in _running_services(state)
        if gone or time.monotonic() > deadline:
            what = "stopped" if gone else f"does not answer on port {port}"
            raise CircuitError(f"service {service.name!r} {what}:\n{_log_tail(state, service)}")
        time.sleep(_READY_POLL_S)


def _stop(state: CircuitState, *services: str) -> None:
    """Stop service containers together, which removes them."""
    if services:
        names = (_owned(state, service) for service in services)
        _podman("rm", "--force", "--ignore", "--time", str(_STOP_GRACE_S), *names)


def _stop_services(state: CircuitState) -> None:
    """Stop every service container of the circuit."""
    _stop(state, *_running_services(state))


def _log_path(state: CircuitState, service: str) -> Path:
    return circuits_dir() / state.project / f"{service}.log"


def _log_tail(state: CircuitState, service: Service) -> str:
    """The last lines a service wrote, without the log driver's prefix."""
    path = _log_path(state, service.name)
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "  (it wrote no log)"
    return "\n".join(f"  {line.split(' ', 3)[-1]}" for line in lines[-_LOG_TAIL_LINES:])


# ── Lookups ─────────────────────────────────────────────


def _recipe(project: ProjectConfig) -> Circuit:
    """The project's circuit; ``CircuitError`` when it has none."""
    if project.circuit is None:
        raise CircuitError(f"project {project.name!r} has no 'circuit:' section in project.yml")
    return project.circuit


def _started(project_name: str) -> CircuitState:
    """The remembered state of a circuit that has been started."""
    state = CircuitState.load(project_name)
    if state is None:
        raise CircuitError(f"the circuit is down. Run: terok circuit up {project_name}")
    return state
