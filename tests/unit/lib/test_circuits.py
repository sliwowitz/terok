# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for running circuits, against a Podman that only remembers what it was told."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from terok.lib.core import config
from terok.lib.core.circuit import (
    Circuit,
    CircuitError,
    CircuitState,
    Rule,
    Service,
)
from terok.lib.orchestration import circuits
from tests.testfs import MOCK_BASE
from tests.testnet import TEST_IP

PROJECT = "demo"
NETWORK = f"terok-circuit-{PROJECT}"
DB, WEB = f"{NETWORK}.db", f"{NETWORK}.web"


@dataclass(frozen=True)
class _Config:
    """The settings circuits change on a sandbox config."""

    circuit_network: str = ""
    circuit_dns: bool = True
    circuit_inbound: tuple[str, ...] = ()
    shield_profiles: tuple[str, ...] = ("dev-standard",)


class FakePodman:
    """Networks and containers, changed by the commands circuits run."""

    def __init__(self) -> None:
        self.version = "5.7.0"
        self.calls: list[tuple[str, ...]] = []
        self.networks: set[str] = set()
        self.containers: dict[str, dict] = {}
        self.network_in_use = False

    def __call__(
        self, *args: str, check: bool = True, timeout: float = 0
    ) -> subprocess.CompletedProcess[str]:
        """Stand in for ``circuits._podman``."""
        self.calls.append(args)
        code, out = self._run(args)
        if check and code:
            raise CircuitError(f"podman {args[0]} failed")
        return subprocess.CompletedProcess(args, code, out, "")

    def _run(self, args: tuple[str, ...]) -> tuple[int, str]:
        match args:
            case ("version", *_):
                return 0, self.version
            case ("network", "exists", name):
                return int(name not in self.networks), ""
            case ("network", "create", *_, name):
                self.networks.add(name)
            case ("network", "rm", name):
                if self.network_in_use:
                    return 2, ""
                self.networks.discard(name)
            case ("network", "ls", *_):
                return 0, "[]"
            case ("run", *_):
                labels = [args[i + 1] for i, arg in enumerate(args) if arg == "--label"]
                self.add(
                    args[args.index("--name") + 1],
                    labels=dict(label.split("=", 1) for label in labels),
                    command=["podman", *args],
                )
            case ("start", name):
                self.containers[name]["State"]["Running"] = True
            case ("rm", *names):
                for name in names:
                    self.containers.pop(name, None)
            case ("ps", *_):
                return 0, "\n".join(self.containers)
            case ("inspect", "--type", _, *names):
                return 0, json.dumps([self.containers[name] for name in names])
            case ("inspect", name, _, what):
                command = json.dumps(self.containers[name]["Config"]["CreateCommand"])
                return 0, command if "CreateCommand" in what else "4711"
        return 0, ""

    def add(
        self,
        name: str,
        *,
        labels: dict[str, str] | None = None,
        command: list[str] | None = None,
        port: int | None = None,
        shielded: bool = True,
    ) -> None:
        """Put a running container on the network."""
        bundle = {"terok.shield.state_dir": f"{MOCK_BASE}/{name}/shield"}
        self.containers[name] = {
            "Name": name,
            "State": {"Running": True},
            "Config": {
                "Labels": labels,
                "Annotations": bundle if shielded else None,
                "CreateCommand": command,
            },
            "HostConfig": {"PortBindings": {f"{port}/tcp": [{}]} if port else None},
        }

    def stop(self, *names: str) -> None:
        """Stop containers behind terok's back."""
        for name in names:
            self.containers[name]["State"]["Running"] = False

    def verbs(self) -> list[str]:
        """What was done, by its first words, without the questions asked in between."""
        asked = {"ps", "inspect", "unshare", "version", "network exists", "network ls"}
        names = [" ".join(call[:2]) if call[0] == "network" else call[0] for call in self.calls]
        return [name for name in names if name not in asked]


class FakeShield:
    """What every member's shield was last told, in place of ``ShieldManager``."""

    inbound: dict[str, tuple[str, ...]] = {}
    launched: dict[str, tuple[object, tuple[str, ...]]] = {}
    refuses: str = ""

    def __init__(self, task_dir: Path, cfg: object) -> None:
        self._dir, self._cfg = task_dir, cfg

    def pre_start(self, container: str, *, project_allow: tuple[str, ...]) -> list[str]:
        """Remember the policy a service was created with."""
        assert self._dir.is_dir()
        self.launched[container] = (self._cfg, project_allow)
        self.inbound[container] = self._cfg.circuit_inbound
        return ["--network", self._cfg.circuit_network]

    def set_inbound(self, container: str, entries: tuple[str, ...]) -> None:
        """Remember the new list, unless this container's shield is to fail."""
        if container == self.refuses:
            raise RuntimeError("the kernel said no")
        self.inbound[container] = entries


def _recipe(**changes: object) -> Circuit:
    fields = {
        "services": (Service("db", "postgres:17"), Service("web", "web:1")),
        "inside": (Rule("web", "db", 5432), Rule("tasks", "web", 8000)),
    }
    return Circuit(**{**fields, **changes})


@pytest.fixture
def project(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A project with a circuit, fit for tasks to join."""
    made = SimpleNamespace(name=PROJECT, circuit=_recipe(), services_mode="socket", runtime="crun")
    monkeypatch.setattr(circuits, "load_project", lambda _name: made)
    monkeypatch.setattr(circuits, "circuits_supported", lambda: True)
    monkeypatch.setattr(circuits, "get_shield_disable_firewall_no_protection", lambda: False)
    return made


@pytest.fixture
def shield(monkeypatch: pytest.MonkeyPatch) -> type[FakeShield]:
    """A fresh fake shield."""
    fake = type("Shield", (FakeShield,), {"inbound": {}, "launched": {}})
    monkeypatch.setattr(circuits, "ShieldManager", fake)
    monkeypatch.setattr(
        circuits, "make_sandbox_config", lambda _project: _Config(circuit_network=NETWORK)
    )
    return fake


@pytest.fixture
def podman(
    monkeypatch: pytest.MonkeyPatch, project: SimpleNamespace, shield: type[FakeShield]
) -> FakePodman:
    """The fake, in place of the real one."""
    fake = FakePodman()
    monkeypatch.setattr(circuits, "_podman", fake)
    monkeypatch.setattr(circuits, "require_host_tool", lambda name: name)
    return fake


def _addresses() -> dict[str, str]:
    state = CircuitState.load(PROJECT)
    assert state is not None
    return dict(state.addresses)


class TestUp:
    """Starting a circuit."""

    def test_nothing_runs_but_the_services(self, podman: FakePodman) -> None:
        """A network and the recipe's containers, in recipe order."""
        assert circuits.circuit_up(PROJECT).up
        assert list(podman.containers) == [DB, WEB]
        assert podman.verbs()[0] == "network create"

    @pytest.mark.parametrize("version", ["4.9.3", "5.5.2"])
    def test_old_podman_is_refused_before_anything_happens(
        self, podman: FakePodman, version: str
    ) -> None:
        """Ubuntu 24.04's Podman gets a sentence, not half a circuit."""
        podman.version = version
        with pytest.raises(CircuitError, match=f"5.6 or newer, and this host has {version}"):
            circuits.circuit_up(PROJECT)
        assert podman.verbs() == []

    def test_a_service_gets_exactly_what_the_recipe_says(
        self, podman: FakePodman, shield: type[FakeShield], project: SimpleNamespace
    ) -> None:
        """No allowlist profile, no name server, the listed ways in and out."""
        project.circuit = _recipe(leaving=(Rule("web", TEST_IP, 443),))
        circuits.circuit_up(PROJECT)
        config, allowed = shield.launched[WEB]
        assert (config.shield_profiles, config.circuit_dns) == ((), False)
        assert config.circuit_inbound == ("10.203.0.128/25:8000",)
        assert allowed == (f"{TEST_IP}:443",)
        config, allowed = shield.launched[DB]
        assert config.circuit_inbound == (f"{_addresses()['web']}:5432",)
        assert allowed == ()

    def test_only_a_changed_service_is_replaced(
        self, podman: FakePodman, project: SimpleNamespace
    ) -> None:
        """Applying an edited recipe leaves the other services running."""
        circuits.circuit_up(PROJECT)
        podman.calls.clear()
        circuits.circuit_up(PROJECT)
        assert podman.verbs() == []
        project.circuit = _recipe(services=(Service("db", "postgres:17"), Service("web", "web:2")))
        circuits.circuit_up(PROJECT)
        (started,) = [call for call in podman.calls if call[0] == "run"]
        assert started[-1] == "web:2"

    def test_an_edited_rule_reaches_running_members(
        self, podman: FakePodman, project: SimpleNamespace, shield: type[FakeShield]
    ) -> None:
        """Rules change in place; nothing is restarted for them."""
        circuits.circuit_up(PROJECT)
        podman.calls.clear()
        project.circuit = _recipe(inside=())
        circuits.circuit_up(PROJECT)
        assert shield.inbound == {DB: (), WEB: ()}
        assert podman.verbs() == []

    def test_a_stopped_service_is_started_not_replaced(self, podman: FakePodman) -> None:
        """After a reboot, say: the container is as good as it was."""
        circuits.circuit_up(PROJECT)
        podman.stop(DB)
        assert not circuits.circuit_status(PROJECT).up
        podman.calls.clear()
        assert circuits.circuit_up(PROJECT).up
        assert podman.verbs() == ["start"]

    def test_moving_to_another_subnet_needs_a_stop(
        self, podman: FakePodman, project: SimpleNamespace
    ) -> None:
        """A standing network keeps its addresses."""
        circuits.circuit_up(PROJECT)
        project.circuit = _recipe(subnet="10.99.1.0/24")
        with pytest.raises(CircuitError, match="terok circuit down"):
            circuits.circuit_up(PROJECT)
        circuits.circuit_down(PROJECT)
        assert circuits.circuit_up(PROJECT).subnet == "10.99.1.0/24"


class TestRunning:
    """Changing and stopping a circuit."""

    @pytest.fixture(autouse=True)
    def _up(self, podman: FakePodman) -> None:
        circuits.circuit_up(PROJECT)

    def test_a_change_goes_to_the_receiving_end(self, shield: type[FakeShield]) -> None:
        """Opening and cutting touch one member's list."""
        shield.inbound.clear()
        circuits.circuit_open(PROJECT, "tasks -> db:5432")
        web = f"{_addresses()['web']}:5432"
        assert shield.inbound == {DB: (web, "10.203.0.128/25:5432")}
        circuits.circuit_cut(PROJECT, "web -> db:5432")
        assert shield.inbound == {DB: ("10.203.0.128/25:5432",)}

    def test_tasks_keep_their_published_ports(
        self, podman: FakePodman, shield: type[FakeShield]
    ) -> None:
        """A rule about tasks reaches stopped ones too; a container without a shield is let be."""
        podman.add("demo-toad-1", port=8080)
        podman.add("demo-cli-2")
        podman.add("by-hand", shielded=False)
        podman.stop("demo-cli-2")
        shield.inbound.clear()
        circuits.circuit_open(PROJECT, "web -> tasks:3000")
        web = f"{_addresses()['web']}:3000"
        assert shield.inbound == {"demo-toad-1": (web, "host:8080"), "demo-cli-2": (web,)}
        circuits.circuit_freeze(PROJECT)
        assert shield.inbound["demo-toad-1"] == ("host:8080",)
        assert shield.inbound[DB] == shield.inbound[WEB] == ()

    def test_failed_change_is_taken_back(
        self, podman: FakePodman, shield: type[FakeShield]
    ) -> None:
        """When one member refuses, the others return to what is remembered."""
        podman.add("demo-cli-1")
        podman.add("demo-cli-2")
        shield.refuses = "demo-cli-2"
        with pytest.raises(CircuitError, match="demo-cli-2.*the kernel said no"):
            circuits.circuit_open(PROJECT, "web -> tasks:3000")
        assert shield.inbound["demo-cli-1"] == ()
        assert circuits.circuit_status(PROJECT).opened == ()

    def test_commands_make_the_same_circuit(self, podman: FakePodman) -> None:
        """Network first, then each service as it was created."""
        network, db, web = circuits.circuit_commands(PROJECT)
        assert network.startswith("podman network create ")
        assert db.startswith("podman run ")
        assert db.endswith(" postgres:17")
        assert web.endswith(" web:1")
        podman("rm", WEB)
        with pytest.raises(CircuitError, match="not started yet: web"):
            circuits.circuit_commands(PROJECT)

    def test_down_waits_for_tasks(self, podman: FakePodman) -> None:
        """Running tasks are named and left alone."""
        podman.add("demo-cli-1")
        with pytest.raises(CircuitError, match="demo-cli-1"):
            circuits.circuit_down(PROJECT)
        assert len(podman.containers) == 3

    def test_down_never_forces_the_network_away(self, podman: FakePodman) -> None:
        """Forcing it would delete the containers of stopped tasks."""
        podman.network_in_use = True
        circuits.circuit_open(PROJECT, "tasks -> db:5432")
        circuits.circuit_down(PROJECT)
        assert not [call for call in podman.calls if call[0] == "network" and "--force" in call]
        status = circuits.circuit_status(PROJECT)
        assert (status.up, status.opened) == (False, ())

    def test_remove_takes_volumes_too_even_after_down(self, podman: FakePodman) -> None:
        """Deleting a project leaves nothing, whether or not its circuit was running."""
        circuits.circuit_down(PROJECT)
        podman.calls.clear()
        assert circuits.circuit_remove(PROJECT)
        assert [call for call in podman.calls if call[:2] == ("volume", "ls")]
        assert not circuits.circuit_remove(PROJECT)


class TestTaskLaunch:
    """What a task on a circuit is started with, and when it is not started."""

    def test_projects_without_a_circuit_are_untouched(self, podman: FakePodman) -> None:
        """Podman is not even asked."""
        plain = SimpleNamespace(name="plain", circuit=None)
        assert circuits.task_circuit_args(plain) == []
        assert config._circuit_overlay(plain) == {}
        assert podman.calls == []

    def test_task_joins(
        self, podman: FakePodman, project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It knows the services by name, and its sandbox knows the network and who may call."""
        project.circuit = _recipe(inside=(Rule("web", "tasks", 3000),))
        circuits.circuit_up(PROJECT)
        db, web = _addresses().values()
        assert circuits.task_circuit_args(project) == [
            *("--add-host", f"db:{db}"),
            *("--add-host", f"web:{web}"),
        ]
        monkeypatch.setattr(config, "circuits_supported", lambda: True)
        assert config._circuit_overlay(project) == {
            "circuit_network": NETWORK,
            "circuit_gateway": "10.203.0.1/24",
            "circuit_inbound": (f"{web}:3000",),
        }

    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [("services_mode", "tcp", "services.mode"), ("runtime", "krun", "krun")],
    )
    def test_settings_that_bypass_the_circuit(
        self, project: SimpleNamespace, field: str, value: str, message: str
    ) -> None:
        """A task that would run beside the circuit does not run."""
        setattr(project, field, value)
        with pytest.raises(CircuitError, match=message):
            circuits.require_circuit(project)

    @pytest.mark.parametrize(
        ("name", "value", "message"),
        [
            ("circuits_supported", False, "update terok"),
            ("get_shield_disable_firewall_no_protection", True, "disabled in config.yml"),
        ],
    )
    def test_installation_that_cannot(
        self,
        project: SimpleNamespace,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        value: bool,
        message: str,
    ) -> None:
        """Neither does one the installed packages cannot protect."""
        monkeypatch.setattr(circuits, name, lambda: value)
        with pytest.raises(CircuitError, match=message):
            circuits.require_circuit(project)

    def test_circuit_that_is_down(self, podman: FakePodman, project: SimpleNamespace) -> None:
        """The message says what to run."""
        with pytest.raises(CircuitError, match="terok circuit up demo"):
            circuits.require_circuit(project)
        circuits.circuit_up(PROJECT)
        podman.stop(WEB)
        with pytest.raises(CircuitError, match="terok circuit up demo"):
            circuits.require_circuit(project)

    def test_circuit_that_is_frozen(self, podman: FakePodman, project: SimpleNamespace) -> None:
        """A task started now would reach nobody."""
        circuits.circuit_up(PROJECT)
        circuits.circuit_freeze(PROJECT)
        with pytest.raises(CircuitError, match="terok circuit thaw demo"):
            circuits.require_circuit(project)
