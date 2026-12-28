# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for circuit recipes, their addresses and their remembered state."""

from __future__ import annotations

from dataclasses import replace

import pytest
from pydantic import ValidationError

from terok.lib.core.circuit import (
    DEFAULT_POOL,
    TASKS,
    Circuit,
    CircuitError,
    CircuitState,
    Rule,
    Service,
    pick_subnet,
    state_path,
    validate_service_name,
    validate_subnet,
)
from terok.lib.core.projects import load_project
from terok.lib.core.yaml_schema import RawCircuitSection
from tests.test_utils import project_env
from tests.testnet import TEST_IP

SUBNET = "10.203.7.0/24"
OUTSIDE = f"web -> {TEST_IP}:443"


def _rules(*texts: str) -> tuple[Rule, ...]:
    return tuple(Rule.parse(text) for text in texts)


@pytest.fixture
def circuit() -> Circuit:
    """A web server in front of a database, with tasks using both."""
    return Circuit(
        services=(Service("db", "postgres"), Service("web", "web")),
        inside=_rules("web -> db:5432", "tasks -> web:8000"),
        leaving=_rules(OUTSIDE),
    )


@pytest.fixture
def state() -> CircuitState:
    """The circuit's state after its first start."""
    return CircuitState("demo", SUBNET).with_services(["db", "web"])


class TestRule:
    """Reading and writing one connection."""

    @pytest.mark.parametrize("text", ["web -> db:5432", " web->db:5432 "])
    def test_round_trip(self, text: str) -> None:
        """Spacing is free on the way in and settled on the way out."""
        assert str(Rule.parse(text)) == "web -> db:5432"

    @pytest.mark.parametrize("text", ["", "web db:5432", "web -> db", "a -> b:0", "a -> b:65536"])
    def test_malformed(self, text: str) -> None:
        """Anything else is refused with the right spelling in the message."""
        with pytest.raises(ValueError, match="web -> db:5432"):
            Rule.parse(text)


class TestRecipe:
    """What a recipe may say."""

    @pytest.mark.parametrize(
        ("inside", "leaving", "message"),
        [
            (["web -> cache:6379"], [], "'cache' is not on the circuit"),
            (["mallory -> web:80"], [], "'mallory' is not on the circuit"),
            ([], [f"db -> {TEST_IP}:443"], "no service named 'db'"),
            ([], ["web -> example.com:443"], "not a range or a host name"),
            ([], ["web -> 203.0.113.0/24:443"], "not a range or a host name"),
            ([], [f"tasks -> {TEST_IP}:443"], "use shield.allow"),
        ],
    )
    def test_rules_must_name_members(
        self, inside: list[str], leaving: list[str], message: str
    ) -> None:
        """A rule about somebody who is not there fails the project's load."""
        with pytest.raises(ValidationError, match=message):
            RawCircuitSection(services={"web": {"image": "w"}}, inside=inside, leaving=leaving)

    @pytest.mark.parametrize("name", ["", "Web", "-web", "a_b", "a.b", "x" * 33, TASKS])
    def test_service_names(self, name: str) -> None:
        """Names must work as container names, and ``tasks`` is taken."""
        with pytest.raises(ValueError, match="service"):
            validate_service_name(name)

    @pytest.mark.parametrize("volume", ["/srv:/data", "../x:/data", "data", "data:rel", "d:/a:z"])
    def test_host_folders_are_refused(self, volume: str) -> None:
        """Only named volumes: a recipe never reaches into the host's files."""
        with pytest.raises(ValidationError, match="invalid volume"):
            RawCircuitSection(services={"web": {"image": "w", "volumes": [volume]}})

    def test_image_cannot_be_an_option(self) -> None:
        """A leading dash would reach podman as a flag."""
        with pytest.raises(ValidationError, match="invalid image"):
            RawCircuitSection(services={"web": {"image": "--privileged"}})

    @pytest.mark.parametrize("subnet", ["10.0.0.0/16", "8.8.8.0/24", "169.254.1.0/24", "nope"])
    def test_subnet_is_a_private_24(self, subnet: str) -> None:
        """Every other range is refused."""
        with pytest.raises(ValueError):  # noqa: PT011 - ipaddress words the syntax errors
            validate_subnet(subnet)

    @pytest.mark.parametrize(
        ("yaml", "services"),
        [
            ("", None),
            ("circuit:\n", None),
            ("circuit:\n  services:\n    web: {image: w, volumes: ['d:/data']}\n", ["web"]),
        ],
    )
    def test_project_yml(self, yaml: str, services: list[str] | None) -> None:
        """A project has a circuit once its recipe names a service."""
        with project_env(f"project:\n  id: demo\n{yaml}", project_name="demo"):
            circuit = load_project("demo").circuit
        assert services == (circuit and [service.name for service in circuit.services])


class TestState:
    """Addresses and live changes."""

    def test_pick_subnet_skips_taken_ones(self) -> None:
        """A free /24 of the pool is found around what podman already uses."""
        assert pick_subnet(["10.203.0.0/23", "fd00::/64"]) == "10.203.2.0/24"
        with pytest.raises(CircuitError, match="circuit.subnet"):
            pick_subnet([str(DEFAULT_POOL)])

    def test_services_keep_their_addresses(self, state: CircuitState) -> None:
        """Adding and dropping services moves nobody else, and never doubles an address."""
        changed = state.with_services(["cache", "web"])
        assert changed.addresses["web"] == state.addresses["web"]
        assert len(set(changed.addresses.values())) == 2

    def test_hardware_addresses_are_stable_and_distinct(self, state: CircuitState) -> None:
        """A restarted service answers under the address tasks already know."""
        assert state.mac("db") == state.with_services(["db"]).mac("db")
        assert state.mac("db") != state.mac("web")

    def test_open_then_cut_leaves_nothing_behind(
        self, circuit: Circuit, state: CircuitState
    ) -> None:
        """Undoing a live change returns to the recipe, in both directions."""
        (extra,) = _rules("tasks -> db:5432")
        opened = state.open(circuit, extra)
        assert extra in opened.effective_inside(circuit)
        assert opened.open(circuit, extra) == opened
        assert opened.close(circuit, extra) == state
        own = circuit.inside[0]
        cut = state.close(circuit, own)
        assert own not in cut.effective_inside(circuit)
        assert cut.open(circuit, own) == state

    def test_cut_needs_something_to_cut(self, circuit: Circuit, state: CircuitState) -> None:
        """A typo must not read as success."""
        with pytest.raises(ValueError, match="nothing on the circuit permits"):
            state.close(circuit, Rule.parse("db -> web:1"))

    def test_save_and_load(self, circuit: Circuit, state: CircuitState) -> None:
        """Everything survives the file, which goes away with the circuit."""
        assert CircuitState.load("demo") is None
        changed = state.open(circuit, Rule.parse("tasks -> db:5432")).close(
            circuit, circuit.inside[0]
        )
        changed.save()
        assert CircuitState.load("demo") == changed
        changed.forget()
        assert CircuitState.load("demo") is None

    def test_damaged_file_is_reported(self, state: CircuitState) -> None:
        """A state that cannot be read is an error, not a circuit that is down."""
        state.save()
        state_path("demo").write_text("{", encoding="utf-8")
        with pytest.raises(CircuitError, match="cannot read the circuit state"):
            CircuitState.load("demo")

    def test_inbound_names_who_may_connect(self, circuit: Circuit, state: CircuitState) -> None:
        """Each member's list holds the addresses of the rules that end at it."""
        web = state.addresses["web"]
        assert state.inbound(circuit, "db") == (f"{web}:5432",)
        assert state.inbound(circuit, "web") == ("10.203.7.128/25:8000",)
        assert state.inbound(circuit, TASKS) == ()
        opened = state.open(circuit, Rule.parse("web -> tasks:3000"))
        assert opened.inbound(circuit, TASKS) == (f"{web}:3000",)
        assert replace(opened, frozen=True).inbound(circuit, TASKS) == ()

    def test_names_fit_the_kernel(self) -> None:
        """A long project name still yields an interface name of at most 15 characters."""
        state = CircuitState("p" * 80, SUBNET)
        assert len(state.bridge) <= 15
        assert state.bridge != CircuitState("p" * 81, SUBNET).bridge
