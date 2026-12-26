# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Project circuits: who sits on a project's own network, and who may talk to whom.

A project's ``circuit:`` section is a recipe.  It names service containers and
the connections they may make; terok's tasks join the same network.  This
module holds the recipe, the addresses and live changes terok remembers for
it, and the nftables ruleset both come to.  Nothing here runs a command:
[`terok.lib.orchestration.circuits`][terok.lib.orchestration.circuits] does.

Two rule lists, because two different questions are asked:

* ``inside`` says which member may open a connection to which other member.
* ``leaving`` says which *service* may open a connection to the outside.
  A task's way out stays with its own shield, which knows names, tiers and
  the operator's live approvals.

Everything not listed is refused.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from .paths import core_state_dir

if TYPE_CHECKING:
    from .project_model import ProjectConfig

TASKS = "tasks"
"""The name rules use for every task container on the circuit."""

DEFAULT_POOL = ipaddress.IPv4Network("10.203.0.0/16")
"""Where terok takes a circuit's subnet from when the recipe names none."""

CIRCUIT_PREFIX = 24
"""Every circuit is a /24: half for services, half for tasks."""

_GATEWAY_OFFSET = 1
_KEEPER_OFFSET = 2
_FIRST_SERVICE_OFFSET = 10
_TASK_PREFIX = CIRCUIT_PREFIX + 1
MAX_SERVICES = 100
_MAC_PREFIX = (0x02, 0x74)
"""Marks a hardware address as locally assigned, so it never meets a real device's."""

_NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?")
_RULE = re.compile(r"\s*(?P<source>[^\s>]+)\s*->\s*(?P<target>[^\s:]+):(?P<port>[0-9]{1,5})\s*")
_MAX_PORT = 65535


class CircuitError(RuntimeError):
    """A circuit could not be started, changed or joined."""


def validate_service_name(name: str) -> str:
    """Return *name* when it can name a service; ``ValueError`` otherwise."""
    if not _NAME.fullmatch(name):
        raise ValueError(
            f"invalid service name {name!r}: use up to 32 lower-case letters, digits and dashes"
        )
    if name == TASKS:
        raise ValueError(f"{TASKS!r} names the project's tasks, not a service")
    return name


@dataclass(frozen=True, order=True)
class Rule:
    """One permitted TCP connection: *source* may open *target* on *port*."""

    source: str
    target: str
    port: int

    @classmethod
    def parse(cls, text: str) -> Rule:
        """Read ``source -> target:port``."""
        match = _RULE.fullmatch(text)
        if match is None or not 1 <= int(match["port"]) <= _MAX_PORT:
            raise ValueError(f"invalid circuit rule {text!r}: write it as 'web -> db:5432'")
        return cls(match["source"], match["target"], int(match["port"]))

    def __str__(self) -> str:
        """The rule as the recipe spells it."""
        return f"{self.source} -> {self.target}:{self.port}"


@dataclass(frozen=True)
class Service:
    """One service container of a recipe."""

    name: str
    image: str
    command: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    volumes: tuple[tuple[str, str], ...] = ()
    """``(volume, path in the container)`` pairs; volumes belong to the circuit."""


@dataclass(frozen=True)
class Circuit:
    """A project's circuit as its recipe describes it."""

    services: tuple[Service, ...] = ()
    inside: tuple[Rule, ...] = ()
    leaving: tuple[Rule, ...] = ()
    subnet: str | None = None

    def __post_init__(self) -> None:
        """Refuse a recipe whose rules name somebody who is not there."""
        names = [service.name for service in self.services]
        if len(names) > MAX_SERVICES:
            raise ValueError(f"a circuit holds at most {MAX_SERVICES} services")
        for rule in self.inside:
            self.check_inside(rule)
        for rule in self.leaving:
            if rule.source == TASKS:
                raise ValueError(
                    f"circuit rule '{rule}': a task's way out is its shield's; use shield.allow"
                )
            if rule.source not in names:
                raise ValueError(f"circuit rule '{rule}': no service named {rule.source!r}")
            _outside_address(rule)
        if self.subnet is not None:
            validate_subnet(self.subnet)

    def check_inside(self, rule: Rule) -> None:
        """Raise ``ValueError`` unless both ends of *rule* are members."""
        members = {TASKS, *(service.name for service in self.services)}
        for end in (rule.source, rule.target):
            if end not in members:
                raise ValueError(
                    f"circuit rule '{rule}': {end!r} is not on the circuit "
                    f"(members: {', '.join(sorted(members))})"
                )


def validate_subnet(text: str) -> str:
    """Return *text* when it is a private IPv4 /24; ``ValueError`` otherwise."""
    network = ipaddress.IPv4Network(text)  # raises ValueError on host bits and bad syntax
    if network.prefixlen != CIRCUIT_PREFIX or not network.is_private or network.is_link_local:
        raise ValueError(f"circuit subnet {text!r} must be a private IPv4 /{CIRCUIT_PREFIX}")
    return str(network)


def _outside_address(rule: Rule) -> str:
    """The IPv4 address or range a leaving rule opens."""
    try:
        return str(ipaddress.IPv4Network(rule.target, strict=False))
    except ValueError as exc:
        raise ValueError(
            f"circuit rule '{rule}': name an IPv4 address or range outside, not a host name"
        ) from exc


# ── What terok remembers ────────────────────────────────


@dataclass(frozen=True)
class CircuitState:
    """The addresses a circuit was given and the operator's live changes to it."""

    project: str
    subnet: str
    addresses: Mapping[str, str] = field(default_factory=dict)
    opened: tuple[Rule, ...] = ()
    cut: tuple[Rule, ...] = ()
    frozen: bool = False

    @property
    def bridge(self) -> str:
        """Interface name of the circuit's bridge — within the kernel's 15 characters."""
        return "tkc" + hashlib.sha256(self.project.encode()).hexdigest()[:10]

    @property
    def table(self) -> str:
        """Name of the circuit's two nftables tables, one per family."""
        return f"terok_{self.bridge}"

    @property
    def network(self) -> str:
        """Name of the Podman network."""
        return f"terok-circuit-{self.project}"

    @property
    def gateway(self) -> str:
        """The bridge's own address, where the circuit's name server answers."""
        return self._address(_GATEWAY_OFFSET)

    @property
    def keeper(self) -> str:
        """Address of the idle container that keeps the network in place."""
        return self._address(_KEEPER_OFFSET)

    @property
    def task_range(self) -> str:
        """The half of the subnet every task gets its address from."""
        return str(list(ipaddress.IPv4Network(self.subnet).subnets(new_prefix=_TASK_PREFIX))[1])

    def mac(self, service: str) -> str:
        """Hardware address of *service*, the same each time it starts.

        Tasks remember which hardware address answers for an IP address.  With
        a new one after a restart, they would not reach the service for up to
        half a minute.
        """
        packed = ipaddress.IPv4Address(self.addresses[service]).packed
        return ":".join(f"{byte:02x}" for byte in (*_MAC_PREFIX, *packed))

    def _address(self, offset: int) -> str:
        return str(ipaddress.IPv4Network(self.subnet).network_address + offset)

    def with_services(self, names: Iterable[str]) -> CircuitState:
        """Give every service in *names* an address; one that has one keeps it."""
        wanted = tuple(names)
        kept = {name: self.addresses[name] for name in wanted if name in self.addresses}
        free = (
            address
            for offset in range(_FIRST_SERVICE_OFFSET, _FIRST_SERVICE_OFFSET + MAX_SERVICES)
            if (address := self._address(offset)) not in kept.values()
        )
        return replace(self, addresses={name: kept.get(name) or next(free) for name in wanted})

    def effective_inside(self, circuit: Circuit) -> tuple[Rule, ...]:
        """The inside rules in force: the recipe's, plus what was opened, less what was cut."""
        rules = dict.fromkeys((*circuit.inside, *self.opened))
        return tuple(rule for rule in rules if rule not in self.cut)

    def open(self, circuit: Circuit, rule: Rule) -> CircuitState:
        """Permit *rule* from now on."""
        circuit.check_inside(rule)
        cut = tuple(r for r in self.cut if r != rule)
        if rule in circuit.inside or rule in self.opened:
            return replace(self, cut=cut)
        return replace(self, cut=cut, opened=(*self.opened, rule))

    def close(self, circuit: Circuit, rule: Rule) -> CircuitState:
        """Stop permitting *rule*; ``ValueError`` when nothing permits it."""
        if rule not in self.effective_inside(circuit):
            raise ValueError(f"nothing on the circuit permits '{rule}'")
        opened = tuple(r for r in self.opened if r != rule)
        cut = (*self.cut, rule) if rule in circuit.inside else self.cut
        return replace(self, opened=opened, cut=cut)

    # ── persistence ──

    def save(self) -> None:
        """Write the state for later commands and launches."""
        path = state_path(self.project)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        staged = path.with_suffix(".tmp")
        staged.write_text(
            json.dumps(
                {
                    "subnet": self.subnet,
                    "addresses": dict(self.addresses),
                    "opened": [str(rule) for rule in self.opened],
                    "cut": [str(rule) for rule in self.cut],
                    "frozen": self.frozen,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(staged, path)

    def forget(self) -> None:
        """Drop the remembered state: the circuit no longer exists."""
        state_path(self.project).unlink(missing_ok=True)

    @classmethod
    def load(cls, project: str) -> CircuitState | None:
        """The remembered state, or ``None`` when the circuit was never started."""
        path = state_path(project)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise CircuitError(f"cannot read the circuit state in {path}: {exc}") from exc
        return cls(
            project=project,
            subnet=validate_subnet(raw["subnet"]),
            addresses={
                name: str(ipaddress.IPv4Address(address))
                for name, address in raw["addresses"].items()
            },
            opened=tuple(Rule.parse(rule) for rule in raw["opened"]),
            cut=tuple(Rule.parse(rule) for rule in raw["cut"]),
            frozen=bool(raw["frozen"]),
        )


def circuits_dir() -> Path:
    """Directory of the circuits' state files and service logs."""
    return core_state_dir() / "circuits"


def state_path(project: str) -> Path:
    """The state file of *project*'s circuit."""
    return circuits_dir() / f"{project}.json"


def circuit_grants(project: ProjectConfig) -> tuple[str, ...]:
    """The service addresses a task's own shield must let through.

    Whole addresses, not ports: on the circuit, the circuit's rules decide,
    so that opening or cutting a connection happens in one place.
    """
    if project.circuit is None:
        return ()
    state = CircuitState.load(project.name)
    return () if state is None else tuple(state.addresses.values())


def pick_subnet(taken: Iterable[str]) -> str:
    """The first free /24 of [`DEFAULT_POOL`][terok.lib.core.circuit.DEFAULT_POOL]."""
    used = [ipaddress.ip_network(subnet, strict=False) for subnet in taken]
    for candidate in DEFAULT_POOL.subnets(new_prefix=CIRCUIT_PREFIX):
        if not any(net.version == 4 and candidate.overlaps(net) for net in used):
            return str(candidate)
    raise CircuitError(f"no free circuit subnet left in {DEFAULT_POOL}; set circuit.subnet")


# ── The ruleset ─────────────────────────────────────────


def ruleset(circuit: Circuit, state: CircuitState) -> str:
    """The nftables script that makes *circuit* true, replacing any earlier version at once.

    Two tables, because Linux asks two different hooks.  Traffic between
    members never leaves the bridge, so the ``bridge`` table judges it.  A
    filter in the routed path would miss it unless a host-wide kernel setting
    happened to send it there.  Traffic that leaves is routed, so the
    ``inet`` table judges that, and what is addressed to the bridge itself.

    Each table first lets everything through that is not this circuit's, so
    other Podman networks of the same user keep working beside it.
    """
    tasks = state.task_range
    where = {TASKS: tasks, **state.addresses}
    inside = [] if state.frozen else state.effective_inside(circuit)
    leaving = [] if state.frozen else circuit.leaving
    bridge, table = state.bridge, state.table

    between: list[str] = []
    for rule in inside:
        source, target = where[rule.source], where[rule.target]
        between += [
            f"ip saddr {source} ip daddr {target} tcp dport {rule.port} accept",
            # The reply direction, without connection tracking: a packet that
            # opens a connection never matches, so the target cannot call back.
            f"ip saddr {target} ip daddr {source} tcp sport {rule.port} "
            "tcp flags & (syn | ack) != syn accept",
        ]
    out = [
        f'iifname "{bridge}" ip saddr {where[rule.source]} '
        f"ip daddr {_outside_address(rule)} tcp dport {rule.port} accept"
        for rule in leaving
    ]
    # A reply may come in; the outgoing direction is matched on every packet,
    # so cutting or freezing also ends a connection that is already open.
    replies = [f'oifname "{bridge}" ct state established,related accept']
    names = [f"ip saddr {tasks} meta l4proto {{ tcp, udp }} th dport 53 accept"]
    if state.frozen:
        replies, names = [], []
    else:
        # A task's shield, inside its own container, decides what gets this far.
        out.append(f'iifname "{bridge}" oifname != "{bridge}" ip saddr {tasks} accept')

    def chain(name: str, hook: str, lines: Iterable[str]) -> list[str]:
        head = f"type filter hook {hook} priority filter; policy accept;"
        return [f"  chain {name} {{", *(f"    {line}" for line in (head, *lines)), "  }"]

    return "\n".join(
        [
            *_fresh_table("bridge", table),
            *chain(
                "inside",
                "forward",
                [
                    f'meta ibrname != "{bridge}" accept',
                    *([] if state.frozen else ["ether type arp accept"]),
                    *between,
                    "counter drop",
                ],
            ),
            "}",
            *_fresh_table("inet", table),
            *chain(
                "leaving",
                "forward",
                [
                    f'iifname != "{bridge}" oifname != "{bridge}" accept',
                    # Bridged packets reach this hook on some hosts; judged above.
                    f'iifname "{bridge}" oifname "{bridge}" accept',
                    *replies,
                    *out,
                    "counter reject",
                ],
            ),
            *chain(
                "gateway",
                "input",
                [
                    f'iifname != "{bridge}" accept',
                    "ct state established,related accept",
                    *names,
                    "counter reject",
                ],
            ),
            "}",
            "",
        ]
    )


def _fresh_table(family: str, name: str) -> list[str]:
    """Open table *name* empty: declared so that the delete never fails, then deleted."""
    return [f"table {family} {name}", f"delete table {family} {name}", f"table {family} {name} {{"]
