# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Run a circuit's generated firewall in the kernel and try every connection.

Network namespaces stand in for the containers, wired to a bridge the way
Podman wires them.  No Podman and no image is needed, only root (or a user
namespace that grants it), ``ip`` and ``nft``.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace

import pytest

from terok.lib.core.circuit import Circuit, CircuitState, Rule, Service, ruleset

pytestmark = [pytest.mark.needs_root]

SUBNET = "10.203.250.0/24"
OUTSIDE = "192.0.2.7"
OUTSIDE_GATEWAY = "192.0.2.1"
TASK_1, TASK_2 = "10.203.250.129", "10.203.250.130"
WEB_PORT, DB_PORT, OTHER_PORT = 8000, 5432, 7000

_SERVER = """
import socket, sys, threading
def serve(port):
    s = socket.create_server(("", port))
    while True:
        c, _ = s.accept()
        threading.Thread(target=lambda c=c: [c.sendall(d) for d in iter(lambda: c.recv(9), b"")],
                         daemon=True).start()
for p in sys.argv[2:]:
    threading.Thread(target=serve, args=(int(p),), daemon=True).start()
print("ready", flush=True)
sys.stdin.read()
"""
_CONNECT = """
import socket, sys
s = socket.create_connection((sys.argv[1], int(sys.argv[2])), 0.7)
s.sendall(b"x"); assert s.recv(1) == b"x"
"""
_HOLD = """
import socket, sys
s = socket.create_connection((sys.argv[1], int(sys.argv[2])), 2)
s.settimeout(1)
for line in sys.stdin:
    try:
        s.sendall(b"x"); print("ok" if s.recv(1) else "dead", flush=True)
    except OSError:
        print("dead", flush=True)
"""


def _sh(*argv: str, stdin: str | None = None) -> None:
    subprocess.run(argv, input=stdin, text=True, check=True, capture_output=True)


def _kernel_matches_bridges(prefix: list[str]) -> bool:
    """Whether the kernel can tell bridges apart (``CONFIG_NFT_BRIDGE_META``).

    Distribution kernels can; a minimal virtual machine's may not.
    """
    script = (
        'table bridge probe { chain c { meta ibrname "x" accept; }; }; delete table bridge probe'
    )
    argv = [*prefix, "nft", "-f", "-"]
    return subprocess.run(argv, input=script, text=True, capture_output=True).returncode == 0


def _may_build_networks() -> bool:
    if not (shutil.which("ip") and shutil.which("nft")):
        return False
    probe = f"tkprobe{uuid.uuid4().hex[:6]}"
    made = subprocess.run(["ip", "netns", "add", probe], capture_output=True).returncode == 0
    if made:
        subprocess.run(["ip", "netns", "del", probe], capture_output=True)
    return made


class World:
    """A router namespace holding the bridge, the members on it, and an outside host."""

    def __init__(self) -> None:
        self.circuit = Circuit(
            services=(Service("db", "-"), Service("web", "-")),
            inside=tuple(
                Rule.parse(r) for r in (f"web -> db:{DB_PORT}", f"tasks -> web:{WEB_PORT}")
            ),
            leaving=(Rule.parse(f"web -> {OUTSIDE}:{WEB_PORT}"),),
        )
        self.state = CircuitState("rules", SUBNET).with_services(["db", "web"])
        self.address = {**self.state.addresses, "task1": TASK_1, "task2": TASK_2, "out": OUTSIDE}
        self.tag = f"tk{uuid.uuid4().hex[:6]}"
        self.servers: list[subprocess.Popen[str]] = []
        self.tells_bridges_apart = False

    def ns(self, name: str) -> str:
        """Namespace name of a member."""
        return f"{self.tag}-{name}"

    def run_in(self, name: str) -> list[str]:
        """Command prefix that runs a program as a member."""
        return ["ip", "netns", "exec", self.ns(name)]

    def build(self) -> None:
        """Create namespaces, bridge, routes and a server on every member."""
        _sh("ip", "netns", "add", self.ns("router"))
        self.tells_bridges_apart = _kernel_matches_bridges(self.run_in("router"))
        router = ["ip", "-n", self.ns("router")]
        _sh(*router, "link", "set", "lo", "up")
        _sh(*router, "link", "add", self.state.bridge, "type", "bridge")
        _sh(*router, "addr", "add", f"{self.state.gateway}/24", "dev", self.state.bridge)
        _sh(*router, "link", "set", self.state.bridge, "up")
        _sh(*self.run_in("router"), "sysctl", "-qw", "net.ipv4.ip_forward=1")
        for index, (name, address) in enumerate(self.address.items()):
            ns, port = self.ns(name), f"v{index}"
            _sh("ip", "netns", "add", ns)
            _sh(*router, "link", "add", port, "type", "veth", "peer", "eth0", "netns", ns)
            if name == "out":
                _sh(*router, "addr", "add", f"{OUTSIDE_GATEWAY}/24", "dev", port)
            else:
                _sh(*router, "link", "set", port, "master", self.state.bridge)
            _sh(*router, "link", "set", port, "up")
            _sh("ip", "-n", ns, "addr", "add", f"{address}/24", "dev", "eth0")
            _sh("ip", "-n", ns, "link", "set", "lo", "up")
            _sh("ip", "-n", ns, "link", "set", "eth0", "up")
            gateway = OUTSIDE_GATEWAY if name == "out" else self.state.gateway
            _sh("ip", "-n", ns, "route", "add", "default", "via", gateway)
        for name in (*self.address, "router"):
            ports = [str(p) for p in (WEB_PORT, DB_PORT, OTHER_PORT, 53)]
            server = subprocess.Popen(
                [*self.run_in(name), sys.executable, "-I", "-c", _SERVER, "-", *ports],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            self.servers.append(server)
            assert server.stdout is not None
            assert server.stdout.readline() == "ready\n"

    def load(self, state: CircuitState | None = None) -> None:
        """Put the ruleset for *state* into the router."""
        text = ruleset(self.circuit, state or self.state)
        if not self.tells_bridges_apart:
            # The router holds one bridge only, so the line that lets other
            # bridges through can go.  Everything else is loaded as generated.
            scope = f'meta ibrname != "{self.state.bridge}" accept'
            assert text.count(scope) == 1
            text = text.replace(scope, "")
        _sh(*self.run_in("router"), "nft", "-f", "-", stdin=text)

    def reaches(self, source: str, target: str, port: int) -> bool:
        """Whether *source* gets an answer from *target* on *port*."""
        address = self.state.gateway if target == "gateway" else self.address[target]
        argv = [*self.run_in(source), sys.executable, "-I", "-c", _CONNECT, address, str(port)]
        return subprocess.run(argv, capture_output=True).returncode == 0

    def close(self) -> None:
        """Stop the servers and remove the namespaces."""
        for server in self.servers:
            server.kill()
            server.wait()
        for name in (*self.address, "router"):
            subprocess.run(["ip", "netns", "del", self.ns(name)], capture_output=True)


@pytest.fixture(scope="module")
def built() -> Iterator[World]:
    """One wired network for the whole module."""
    if not _may_build_networks():
        pytest.skip("needs ip, nft and the right to create network namespaces")
    world = World()
    try:
        world.build()
        yield world
    finally:
        world.close()


@pytest.fixture
def world(built: World) -> World:
    """The network with the recipe's own rules in force."""
    built.load()
    return built


ALLOWED = [
    ("web", "db", DB_PORT),
    ("task1", "web", WEB_PORT),
    ("task2", "web", WEB_PORT),
    ("web", "out", WEB_PORT),
    # A task's own shield filters this one, inside the task.
    ("task1", "out", WEB_PORT),
    ("task1", "gateway", 53),
]
REFUSED = [
    ("db", "web", WEB_PORT),
    ("web", "db", OTHER_PORT),
    ("task1", "db", DB_PORT),
    ("web", "task1", WEB_PORT),
    ("task1", "task2", OTHER_PORT),
    ("db", "out", WEB_PORT),
    ("web", "out", OTHER_PORT),
    ("out", "web", WEB_PORT),
    ("out", "task1", OTHER_PORT),
    ("web", "gateway", 53),
    ("web", "gateway", WEB_PORT),
    ("task1", "gateway", WEB_PORT),
]


def test_everything_connects_without_rules(built: World) -> None:
    """The control: each refusal below is the firewall's doing, not bad wiring."""
    _sh(*built.run_in("router"), "nft", "flush", "ruleset")
    failed = [c for c in (*ALLOWED, *REFUSED) if not built.reaches(*c)]
    assert failed == []


@pytest.mark.parametrize("bridge_nf", ["0", "1"])
def test_recipe_is_what_the_kernel_does(world: World, bridge_nf: str) -> None:
    """Listed connections work and all others fail, whichever way the host is set up."""
    key = "net.bridge.bridge-nf-call-iptables"
    done = subprocess.run(
        [*world.run_in("router"), "sysctl", "-qw", f"{key}={bridge_nf}"], capture_output=True
    )
    if done.returncode != 0 and bridge_nf == "1":
        pytest.skip("this kernel has no br_netfilter")
    assert [c for c in ALLOWED if not world.reaches(*c)] == []
    assert [c for c in REFUSED if world.reaches(*c)] == []


def test_open_and_cut_take_effect_live(world: World) -> None:
    """A connection opens on a running circuit, and closes again."""
    rule = Rule.parse(f"tasks -> db:{DB_PORT}")
    opened = world.state.open(world.circuit, rule)
    world.load(opened)
    assert world.reaches("task1", "db", DB_PORT)
    world.load(opened.close(world.circuit, rule))
    assert not world.reaches("task1", "db", DB_PORT)


@pytest.mark.parametrize(
    ("source", "target", "port"), [("web", "db", DB_PORT), ("web", "out", WEB_PORT)]
)
def test_freeze_stops_an_open_connection(world: World, source: str, target: str, port: int) -> None:
    """Traffic already flowing stops too, and resumes after a thaw."""
    argv = [*world.run_in(source), sys.executable, "-I", "-c", _HOLD]
    with subprocess.Popen(
        [*argv, world.address[target], str(port)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as held:
        assert held.stdin is not None and held.stdout is not None

        def ping() -> str:
            held.stdin.write("\n")
            held.stdin.flush()
            return held.stdout.readline().strip()

        assert ping() == "ok"
        world.load(replace(world.state, frozen=True))
        assert ping() == "dead"
        assert not world.reaches("task1", "web", WEB_PORT)
        world.load()
        time.sleep(0.1)
        held.kill()
    assert world.reaches("task1", "web", WEB_PORT)


def test_two_circuits_side_by_side(world: World) -> None:
    """Another circuit's rules in the same namespace change nothing for this one."""
    if not world.tells_bridges_apart:
        pytest.skip("this kernel cannot match on a bridge's name")
    other = CircuitState("other", "10.203.251.0/24", frozen=True)
    _sh(*world.run_in("router"), "nft", "-f", "-", stdin=ruleset(Circuit(), other))
    assert [c for c in ALLOWED if not world.reaches(*c)] == []
