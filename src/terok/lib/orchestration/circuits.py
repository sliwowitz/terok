# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Run a project's circuit: its network and its service containers.

The recipe comes from [`terok.lib.core.circuit`][terok.lib.core.circuit]; this
module puts it into effect with Podman and the shield.

Every service is a shielded container like a task.  Its rules sit in its own
network namespace, and the shield's OCI hook loads them each time the
container starts, whoever starts it.  So a plain ``podman start`` brings a
service back as it was, a container whose rules cannot be loaded does not
start, and nothing has to stay running to hold the circuit together.

The receiving end decides who may connect to it.  A live change is therefore
one new list for one member, which
[`ShieldManager.set_inbound`][terok_sandbox.ShieldManager.set_inbound] puts
into the running rules and into what the next start loads.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import subprocess  # noqa: S404 - drives podman with argv built here  # nosec B404
import sys
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from terok_util import require_host_tool

from terok.lib.integrations.sandbox import ShieldManager

from ..core.circuit import (
    TASKS,
    CircuitError,
    CircuitState,
    Rule,
    circuits_dir,
    pick_subnet,
)
from ..core.config import (
    circuits_supported,
    get_shield_disable_firewall_no_protection,
    make_sandbox_config,
)
from ..core.projects import load_project

if TYPE_CHECKING:
    from ..core.circuit import Circuit, Service
    from ..core.project_model import ProjectConfig

MIN_PODMAN = (5, 6)
"""Oldest Podman a circuit runs on.  The only place this is decided."""

_SHIELD_STATE_ANNOTATION = "terok.shield.state_dir"
"""Where a shielded container says its rules are kept."""

_CIRCUIT_LABEL = "terok.circuit"
_RECIPE_LABEL = "terok.circuit.recipe"
_READY_TIMEOUT_S = 60.0
_READY_POLL_S = 0.5
_LOG_TAIL_LINES = 15
_STOP_GRACE_S = 10

_PROBE = "import socket,sys\nsocket.create_connection((sys.argv[1], int(sys.argv[2])), 1).close()\n"
"""Run in a service's own network namespace to see whether a service answers yet."""


@dataclass(frozen=True)
class MemberStatus:
    """One member as [`circuit_status`][terok.lib.orchestration.circuits.circuit_status] found it."""

    name: str
    address: str
    running: bool


@dataclass(frozen=True)
class _Member:
    """One container on the circuit, running or not."""

    container: str
    role: str
    """The service's name, or ``tasks``."""
    running: bool
    recipe: str
    """Fingerprint of the recipe a service was created from; empty for a task."""
    shield_dir: Path | None
    """Directory of its shield bundle; ``None`` for a container without a shield."""
    published: tuple[int, ...]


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
    project = load_project(project_name)
    circuit = _recipe(project)
    _require_installation()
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
    if not _network_exists(state):
        _podman(*_network_command(state))
    # What an edited recipe no longer permits ends before anything new starts.
    _admit(project, state)
    _start_services(project, state)
    return circuit_status(project_name)


def circuit_down(project_name: str) -> None:
    """Remove the service containers and forget live changes; volumes stay."""
    state = _started(project_name)
    if tasks := _running_tasks(state):
        raise CircuitError(
            f"tasks are still running on the circuit: {', '.join(tasks)}. Stop them first"
        )
    _remove_services(state)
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
    shutil.rmtree(circuits_dir() / state.project, ignore_errors=True)
    state.forget()
    return True


def circuit_reset(project_name: str) -> CircuitStatus:
    """Start the services again with empty volumes; tasks and rules stay."""
    project = load_project(project_name)
    _require_installation()
    state = _started(project_name)
    _remove_services(state)
    _remove_volumes(state)
    _start_services(project, state)
    return circuit_status(project_name)


def circuit_commands(project_name: str) -> tuple[str, ...]:
    """The podman commands that make the circuit as it stands, in order, for a shell.

    They need the shield's files that ``terok circuit up`` wrote, and nothing
    else of terok's.
    """
    circuit = _recipe(load_project(project_name))
    state = _started(project_name)
    created = {
        member.role: json.loads(
            _podman(
                "inspect", member.container, "--format", "{{json .Config.CreateCommand}}"
            ).stdout
        )
        for member in _members(state)
        if member.role != TASKS
    }
    if missing := [s.name for s in circuit.services if s.name not in created]:
        raise CircuitError(
            f"not started yet: {', '.join(missing)}. Run: terok circuit up {project_name}"
        )
    before = [_network_command(state)]
    before += (_volume_command(state, v) for s in circuit.services for v, _path in s.volumes)
    return tuple(
        shlex.join(command)
        for command in (
            *(("podman", *arguments) for arguments in dict.fromkeys(before)),
            *(created[service.name] for service in circuit.services),
        )
    )


def circuit_open(project_name: str, rule: str) -> tuple[Rule, ...]:
    """Permit *rule* now, until the circuit goes down; return the rules in force."""
    return _change_rules(project_name, lambda circuit, state: state.open(circuit, Rule.parse(rule)))


def circuit_cut(project_name: str, rule: str) -> tuple[Rule, ...]:
    """Refuse *rule* now, ending what it carries; return the rules in force."""
    return _change_rules(
        project_name, lambda circuit, state: state.close(circuit, Rule.parse(rule))
    )


def circuit_freeze(project_name: str, *, frozen: bool = True) -> None:
    """Refuse every connection between members, or permit them again; nothing is restarted."""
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
    members = _members(state)
    running = {member.role for member in members if member.running}
    return CircuitStatus(
        up=running >= {service.name for service in circuit.services},
        frozen=state.frozen,
        subnet=state.subnet,
        services=tuple(
            MemberStatus(s.name, state.addresses.get(s.name, ""), s.name in running)
            for s in circuit.services
        ),
        tasks=tuple(m.container for m in members if m.running and m.role == TASKS),
        inside=state.effective_inside(circuit),
        opened=state.opened,
        cut=state.cut,
        leaving=circuit.leaving,
    )


# ── Task launches ───────────────────────────────────────


def task_circuit_args(project: ProjectConfig) -> list[str]:
    """The extra ``podman run`` flags of a task on the project's circuit; empty without one.

    Refuses the launch when the task would run beside the circuit instead of
    on it.
    """
    if project.circuit is None:
        return []
    return _host_flags(require_circuit(project))


def require_circuit(project: ProjectConfig) -> CircuitState:
    """The state of *project*'s running circuit; ``CircuitError`` when a task cannot join it."""
    _require_installation()
    for blocked, reason in (
        (project.services_mode != "socket", "services.mode must be 'socket'"),
        (project.runtime == "krun", "run.runtime 'krun' has its own network"),
    ):
        if blocked:
            raise CircuitError(f"a task cannot join the project's circuit: {reason}")
    state = CircuitState.load(project.name)
    running = {m.role for m in _members(state) if m.running} if state else set()
    if state is None or not running >= state.addresses.keys():
        raise CircuitError(f"the project's circuit is down. Run: terok circuit up {project.name}")
    if state.frozen:
        raise CircuitError(
            f"the project's circuit is frozen. Run: terok circuit thaw {project.name}"
        )
    return state


def _require_installation() -> None:
    """Refuse when the installed packages or their settings cannot protect a member."""
    if not circuits_supported():
        raise CircuitError(
            "the installed terok-sandbox and terok-shield do not know circuits; update terok"
        )
    if get_shield_disable_firewall_no_protection():
        raise CircuitError("a circuit needs the shield, which is disabled in config.yml")


# ── Podman ──────────────────────────────────────────────


def _podman(
    *args: str, check: bool = True, timeout: float = 120.0
) -> subprocess.CompletedProcess[str]:
    """Run podman; a failure becomes a ``CircuitError`` with what podman said."""
    try:
        done = subprocess.run(  # noqa: S603 - argv is fixed verbs plus validated names  # nosec B603 B607
            ["podman", *args],
            executable=require_host_tool("podman"),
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


def _owned(state: CircuitState, name: str) -> str:
    """Podman name of the circuit's service or volume *name*.

    Neither holds a dot, so two projects can never come to the same name.
    """
    return f"{state.network}.{name}"


def _label(state: CircuitState) -> str:
    return f"{_CIRCUIT_LABEL}={state.project}"


def _network_exists(state: CircuitState) -> bool:
    return _podman("network", "exists", state.network, check=False).returncode == 0


def _network_command(state: CircuitState) -> tuple[str, ...]:
    """The podman arguments that create the circuit's network."""
    return (
        *("network", "create", "--driver", "bridge", "--interface-name", state.bridge),
        *("--subnet", state.subnet, "--gateway", state.gateway, "--ip-range", state.task_range),
        *("--opt", "isolate=true", "--label", _label(state), state.network),
    )


def _volume_command(state: CircuitState, volume: str) -> tuple[str, ...]:
    """The podman arguments that create one of the circuit's volumes."""
    return ("volume", "create", "--ignore", "--label", _label(state), _owned(state, volume))


def _remove_volumes(state: CircuitState) -> None:
    """Delete the volumes of the circuit's services."""
    listed = _podman("volume", "ls", "--quiet", "--filter", f"label={_label(state)}")
    if volumes := listed.stdout.split():
        _podman("volume", "rm", *volumes)


def _host_flags(state: CircuitState) -> list[str]:
    """The flags that let a member find the services by name."""
    return [
        flag
        for name, address in state.addresses.items()
        for flag in ("--add-host", f"{name}:{address}")
    ]


# ── Members ─────────────────────────────────────────────


def _members(state: CircuitState) -> list[_Member]:
    """Every container on the circuit, stopped ones included."""
    listed = _podman("ps", "--all", "--quiet", "--filter", f"network={state.network}")
    if not (ids := listed.stdout.split()):
        return []
    own = _owned(state, "")
    # One that vanishes in between fails the whole inspect; its row is simply missing.
    found = _podman("inspect", "--type", "container", *ids, check=False).stdout
    members = []
    for entry in json.loads(found or "[]"):
        config = entry["Config"]
        recipe = (config.get("Labels") or {}).get(_RECIPE_LABEL, "")
        bundle = (config.get("Annotations") or {}).get(_SHIELD_STATE_ANNOTATION)
        bindings = entry["HostConfig"].get("PortBindings") or {}
        members.append(
            _Member(
                container=entry["Name"],
                role=entry["Name"].removeprefix(own) if recipe else TASKS,
                running=entry["State"]["Running"],
                recipe=recipe,
                shield_dir=Path(bundle).parent if bundle else None,
                published=tuple(
                    int(port.removesuffix("/tcp")) for port in bindings if port.endswith("/tcp")
                ),
            )
        )
    return sorted(members, key=lambda member: member.container)


def _running_tasks(state: CircuitState) -> list[str]:
    """Running containers on the circuit that are not its services."""
    return [m.container for m in _members(state) if m.running and m.role == TASKS]


def _admit(project: ProjectConfig, state: CircuitState, roles: Collection[str] = ()) -> None:
    """Tell members who may connect to them: those with one of *roles*, or everybody.

    A stopped member learns it for its next start.  A container somebody put
    on the network without a shield has no list to change.
    """
    circuit = _recipe(project)
    for member in _members(state):
        if member.shield_dir is None or (roles and member.role not in roles):
            continue
        hosts = tuple(f"host:{port}" for port in member.published)
        shield: Any = ShieldManager(member.shield_dir, make_sandbox_config(project))
        try:
            shield.set_inbound(member.container, (*state.inbound(circuit, member.role), *hosts))
        except (RuntimeError, ValueError, OSError) as exc:
            raise CircuitError(f"cannot change the rules of {member.container}: {exc}") from exc


def _change_rules(
    project_name: str, change: Callable[[Circuit, CircuitState], CircuitState]
) -> tuple[Rule, ...]:
    """Apply *change* to a running circuit; it is remembered only once every member has it."""
    project = load_project(project_name)
    circuit = _recipe(project)
    state = _started(project_name)
    changed = change(circuit, state)
    before, after = (
        {role: s.inbound(circuit, role) for role in (TASKS, *s.addresses)} for s in (state, changed)
    )
    if roles := {role for role in after if after[role] != before[role]}:
        try:
            _admit(project, changed, roles)
        except CircuitError:
            _admit(project, state, roles)
            raise
    changed.save()
    return changed.effective_inside(circuit)


# ── Services ────────────────────────────────────────────


def _recipe_mark(service: Service, state: CircuitState, leaving: Collection[str]) -> str:
    """Fingerprint of everything a service container was created from."""
    parts = (service.image, service.command, sorted(service.env.items()), service.volumes, leaving)
    return hashlib.sha256(repr((parts, sorted(state.addresses.items()))).encode()).hexdigest()[:16]


def _start_services(project: ProjectConfig, state: CircuitState) -> None:
    """Start, in recipe order, every service that is not running as the recipe says."""
    circuit = _recipe(project)
    found = {member.role: member for member in _members(state) if member.role != TASKS}
    _remove(state, *(found.keys() - {service.name for service in circuit.services}))
    for service in circuit.services:
        leaving = tuple(f"{r.target}:{r.port}" for r in circuit.leaving if r.source == service.name)
        mark = _recipe_mark(service, state, leaving)
        member = found.get(service.name)
        if member is None or member.recipe != mark:
            _create(project, service, state, leaving, mark)
        elif not member.running:
            _podman("start", member.container)
        # The next service may need this one, so wait until it answers on
        # every port another member is meant to use.
        for port in sorted({r.port for r in circuit.inside if r.target == service.name}):
            _wait_for(service, state, port)


def _create(
    project: ProjectConfig,
    service: Service,
    state: CircuitState,
    leaving: tuple[str, ...],
    mark: str,
) -> None:
    """Create and start one service container, in place of an earlier one."""
    name = _owned(state, service.name)
    _remove(state, service.name)
    for volume, _path in service.volumes:
        _podman(*_volume_command(state, volume))
    # Only what the recipe says, so no allowlist profile and no name server.
    policy: dict[str, Any] = {
        "shield_profiles": (),
        "circuit_dns": False,
        "circuit_inbound": state.inbound(_recipe(project), service.name),
    }
    config = replace(make_sandbox_config(project), **policy)
    bundle = circuits_dir() / state.project / service.name
    bundle.mkdir(parents=True, exist_ok=True, mode=0o700)
    volumes = ((_owned(state, volume), path) for volume, path in service.volumes)
    _podman(
        *("run", "--detach", "--name", name, "--hostname", service.name),
        *("--label", _label(state), "--label", f"{_RECIPE_LABEL}={mark}"),
        *ShieldManager(bundle, config).pre_start(name, project_allow=leaving),
        *("--ip", state.addresses[service.name], "--mac-address", state.mac(service.name)),
        *("--security-opt", "no-new-privileges"),
        *_host_flags(state),
        *(flag for key, value in service.env.items() for flag in ("--env", f"{key}={value}")),
        *(flag for volume, path in volumes for flag in ("--volume", f"{volume}:{path}")),
        service.image,
        *service.command,
        timeout=900.0,  # the first run downloads the image
    )


def _wait_for(service: Service, state: CircuitState, port: int) -> None:
    """Wait until *service* accepts connections on *port*.

    Asked from inside its own network namespace, where its rules let
    everything through.
    """
    name, address = _owned(state, service.name), state.addresses[service.name]
    probe = (sys.executable, "-I", "-c", _PROBE, address, str(port))
    deadline = time.monotonic() + _READY_TIMEOUT_S
    while True:
        pid = _podman("inspect", name, "--format", "{{.State.Pid}}").stdout.strip()
        enter = ("unshare", require_host_tool("nsenter"), f"--net=/proc/{pid}/ns/net")
        gone = pid == "0"
        if not gone and _podman(*enter, *probe, check=False).returncode == 0:
            return
        if gone or time.monotonic() > deadline:
            what = "stopped" if gone else f"does not answer on port {port}"
            raise CircuitError(f"service {service.name!r} {what}:\n{_log_tail(name)}")
        time.sleep(_READY_POLL_S)


def _remove(state: CircuitState, *services: str) -> None:
    """Stop and remove service containers together."""
    if services:
        names = (_owned(state, service) for service in services)
        _podman("rm", "--force", "--ignore", "--time", str(_STOP_GRACE_S), *names)


def _remove_services(state: CircuitState) -> None:
    """Remove every service container of the circuit."""
    _remove(state, *(member.role for member in _members(state) if member.role != TASKS))


def _log_tail(container: str) -> str:
    """The last lines a service wrote."""
    done = _podman("logs", "--tail", str(_LOG_TAIL_LINES), container, check=False)
    lines = (done.stdout + done.stderr).splitlines()
    return "\n".join(f"  {line}" for line in lines) or "  (it wrote no log)"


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
