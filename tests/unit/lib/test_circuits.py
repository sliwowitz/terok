# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for running circuits, against a Podman that only remembers what it was told."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from terok.lib.core import config
from terok.lib.core.circuit import (
    Circuit,
    CircuitError,
    CircuitState,
    Rule,
    Service,
    circuit_grants,
)
from terok.lib.orchestration import circuits

PROJECT = "demo"
NETWORK = f"terok-circuit-{PROJECT}"


class FakePodman:
    """Networks, containers and nftables tables, changed by the commands circuits run."""

    def __init__(self) -> None:
        self.version = "5.7.0"
        self.calls: list[tuple[str, ...]] = []
        self.networks: set[str] = set()
        self.containers: dict[str, dict[str, str]] = {}
        self.tables: set[str] = set()
        self.nft_fails = False
        self.network_in_use = False

    def __call__(
        self, *args: str, stdin: str | None = None, check: bool = True, timeout: float = 0
    ) -> subprocess.CompletedProcess[str]:
        """Stand in for ``circuits._podman``."""
        self.calls.append(args)
        code, out = self._run(args, stdin or "")
        if check and code:
            raise CircuitError(f"podman {args[0]} failed")
        return subprocess.CompletedProcess(args, code, out, "")

    def _run(self, args: tuple[str, ...], stdin: str) -> tuple[int, str]:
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
            case ("unshare", _, "nft", "-f", "-"):
                if self.nft_fails:
                    return 1, ""
                self._load(stdin)
            case ("unshare", _, "nft", "list", "tables"):
                return 0, "\n".join(sorted(self.tables))
            case ("run", *_):
                name = args[args.index("--name") + 1]
                labels = [args[i + 1] for i, arg in enumerate(args) if arg == "--label"]
                self.containers[name] = dict(label.split("=", 1) for label in labels)
            case ("pod", "exists", _):
                return 1, ""
            case ("rm", *names):
                for name in names:
                    self.containers.pop(name, None)
            case ("ps", *_):
                rows = [{"Names": [n], "Labels": c} for n, c in self.containers.items()]
                if any(arg.startswith("label=") for arg in args):
                    rows = [row for row in rows if "terok.circuit.recipe" in row["Labels"]]
                return 0, json.dumps(rows)
        return 0, ""

    def _load(self, script: str) -> None:
        for line in script.splitlines():
            if line.startswith("delete "):
                self.tables.discard(line.removeprefix("delete "))
            elif line.startswith("table "):
                self.tables.add(line.removesuffix(" {"))

    def verbs(self) -> list[str]:
        """What was done, by its first words, without the questions asked in between."""
        asked = {"ps", "version", "network exists", "network ls", "pod exists"}
        names = [
            " ".join(call[:2]) if call[0] in {"network", "pod"} else call[0] for call in self.calls
        ]
        return [name for name in names if name not in asked]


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
def podman(monkeypatch: pytest.MonkeyPatch, project: SimpleNamespace) -> FakePodman:
    """The fake, in place of the real one."""
    fake = FakePodman()
    monkeypatch.setattr(circuits, "_podman", fake)
    monkeypatch.setattr(circuits, "require_host_tool", lambda name: name)
    return fake


class TestUp:
    """Starting a circuit."""

    def test_rules_come_before_the_first_service(self, podman: FakePodman) -> None:
        """Network, keeper, rules, a look at the rules, and only then the services."""
        status = circuits.circuit_up(PROJECT)
        assert status.up
        assert podman.verbs()[:6] == [
            *("network create", "pod create", "pod start"),
            *("unshare", "unshare", "run"),
        ]

    @pytest.mark.parametrize("version", ["4.9.3", "5.5.2"])
    def test_old_podman_is_refused_before_anything_happens(
        self, podman: FakePodman, version: str
    ) -> None:
        """Ubuntu 24.04's Podman gets a sentence, not half a circuit."""
        podman.version = version
        with pytest.raises(CircuitError, match=f"5.6 or newer, and this host has {version}"):
            circuits.circuit_up(PROJECT)
        assert podman.verbs() == []

    def test_no_service_starts_without_rules(self, podman: FakePodman) -> None:
        """A ruleset the kernel refuses stops the start."""
        podman.nft_fails = True
        with pytest.raises(CircuitError):
            circuits.circuit_up(PROJECT)
        assert "run" not in podman.verbs()

    def test_only_a_changed_service_is_replaced(
        self, podman: FakePodman, project: SimpleNamespace
    ) -> None:
        """Applying an edited recipe leaves the other services running."""
        circuits.circuit_up(PROJECT)
        podman.calls.clear()
        circuits.circuit_up(PROJECT)
        assert "run" not in podman.verbs()
        project.circuit = _recipe(services=(Service("db", "postgres:17"), Service("web", "web:2")))
        circuits.circuit_up(PROJECT)
        (started,) = [call for call in podman.calls if call[0] == "run"]
        assert started[-1] == "web:2"

    def test_services_get_no_say_over_the_network(self, podman: FakePodman) -> None:
        """A service can neither change its address nor forge packets."""
        circuits.circuit_up(PROJECT)
        started = next(call for call in podman.calls if call[0] == "run")
        assert started[started.index("--cap-drop") + 1] == "NET_ADMIN,NET_RAW"
        assert started[started.index("--network") + 1] == NETWORK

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

    def test_live_change_is_remembered_only_once_in_force(self, podman: FakePodman) -> None:
        """After a refused ruleset, the state still says what the kernel does."""
        podman.nft_fails = True
        with pytest.raises(CircuitError):
            circuits.circuit_cut(PROJECT, "web -> db:5432")
        assert circuits.circuit_status(PROJECT).cut == ()
        podman.nft_fails = False
        circuits.circuit_cut(PROJECT, "web -> db:5432")
        assert circuits.circuit_status(PROJECT).cut == (Rule("web", "db", 5432),)

    def test_services_without_rules_are_stopped(self, podman: FakePodman) -> None:
        """Should the rules vanish, the next command does not leave services running."""
        podman.tables.clear()
        with pytest.raises(CircuitError, match="services were stopped"):
            circuits.circuit_freeze(PROJECT)
        assert podman.containers == {}

    def test_down_waits_for_tasks(self, podman: FakePodman) -> None:
        """Running tasks are named and left alone."""
        podman.containers["demo-cli-1"] = {}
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
        with pytest.raises(CircuitError, match="is down. Run: terok circuit up demo"):
            circuits.circuit_freeze(PROJECT)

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
        assert circuits.task_circuit_args(plain, ["-p", "1:1"]) == []
        assert config._circuit_overlay(plain) == {}
        assert podman.calls == []

    def test_task_joins(self, podman: FakePodman, project: SimpleNamespace) -> None:
        """It knows the services by name, and its shield lets their addresses through."""
        circuits.circuit_up(PROJECT)
        state = CircuitState.load(PROJECT)
        assert state is not None
        assert circuits.task_circuit_args(project, []) == [
            *("--add-host", f"db:{state.addresses['db']}"),
            *("--add-host", f"web:{state.addresses['web']}"),
        ]
        assert circuit_grants(project) == tuple(state.addresses.values())

    def test_sandbox_gets_the_network(
        self, podman: FakePodman, project: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With a sandbox that knows circuits, its config names this one."""
        circuits.circuit_up(PROJECT)
        monkeypatch.setattr(config, "circuits_supported", lambda: True)
        overlay = config._circuit_overlay(project)
        assert overlay["circuit_network"] == NETWORK
        assert overlay["circuit_gateway"].endswith(".1")

    @pytest.mark.parametrize("flag", ["-p", "-p8080:80", "-P", "--publish=8080:80"])
    def test_published_ports_are_refused(self, project: SimpleNamespace, flag: str) -> None:
        """The task's shield would drop what comes in."""
        with pytest.raises(CircuitError, match="publish a port"):
            circuits.task_circuit_args(project, [flag])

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
            ("get_shield_disable_firewall_no_protection", True, "shield is disabled"),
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
        podman.tables.clear()
        with pytest.raises(CircuitError, match="terok circuit up demo"):
            circuits.require_circuit(project)
