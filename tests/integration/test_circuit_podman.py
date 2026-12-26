# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Run a web server and a Postgres server as a project circuit on real Podman.

Plain containers on the circuit's network stand in for tasks, so what is
tested is the circuit: its addresses, rules, live changes and volumes.
"""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from terok.lib.core.circuit import CircuitState
from terok.lib.core.yaml_schema import RawCircuitSection
from terok.lib.orchestration import circuits

from .conftest import podman_missing

pytestmark = [pytest.mark.needs_podman, pytest.mark.needs_internet, podman_missing]

PYTHON_IMAGE = "docker.io/library/python:3.13-alpine"
POSTGRES_IMAGE = "docker.io/library/postgres:17-alpine"
DATA = "/var/lib/postgresql/data"

# Answers over HTTP with what the database says to a TLS request: "N", from Postgres only.
_WEB = """
import http.server, signal, socket
signal.signal(signal.SIGTERM, lambda *_: exit())
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with socket.create_connection(("db", 5432), 2) as s:
            s.sendall(bytes([0, 0, 0, 8, 4, 210, 22, 47])); answer = s.recv(1)
        self.send_response(200); self.end_headers(); self.wfile.write(b"db:" + answer)
http.server.ThreadingHTTPServer(("", 8000), H).serve_forever()
"""
_CONNECT = "import socket,sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 1.5)"
_LISTEN = "import socket,time; s = socket.create_server(('', 7000)); time.sleep(900)"

RECIPE = {
    "services": {
        "db": {
            "image": POSTGRES_IMAGE,
            "env": {"POSTGRES_PASSWORD": "dev"},
            "volumes": [f"data:{DATA}"],
        },
        "web": {"image": PYTHON_IMAGE, "command": ["python", "-c", _WEB]},
    },
    "inside": ["web -> db:5432", "tasks -> web:8000"],
}


def _podman(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(["podman", *args], capture_output=True, text=True, check=False)
    assert done.returncode == 0 or not check, done.stderr
    return done


@pytest.fixture
def project(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[str]:
    """A project whose recipe is the web server and the database, removed afterwards."""
    try:
        circuits._require_modern_podman()
    except circuits.CircuitError as exc:
        pytest.skip(str(exc))
    name = f"itest-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("TEROK_STATE_DIR", str(tmp_path_factory.mktemp("state")))
    recipe = SimpleNamespace(name=name, circuit=RawCircuitSection(**RECIPE).to_circuit())
    monkeypatch.setattr(circuits, "load_project", lambda _name: recipe)
    try:
        yield name
    finally:
        _podman("rm", "--force", "--ignore", "--time", "0", *(f"{name}-task{n}" for n in (1, 2)))
        circuits.circuit_remove(name)


def _start_task(project: str, number: int) -> str:
    state = CircuitState.load(project)
    assert state is not None
    name = f"{project}-task{number}"
    hosts = [f"--add-host={host}:{address}" for host, address in state.addresses.items()]
    _podman(
        *("run", "--detach", "--name", name, "--network", state.network, *hosts),
        *(PYTHON_IMAGE, "python", "-c", _LISTEN),
    )
    return name


def _reaches(container: str, host: str, port: int) -> bool:
    argv = ("exec", container, "python", "-c", _CONNECT, host, str(port))
    return _podman(*argv, check=False).returncode == 0


def _address(container: str) -> str:
    networks = json.loads(_podman("inspect", container).stdout)[0]["NetworkSettings"]["Networks"]
    return next(iter(networks.values()))["IPAddress"]


def test_web_server_and_postgres(project: str) -> None:
    """The whole life of a circuit, from its first start to its removal."""
    status = circuits.circuit_up(project)
    assert status.up
    assert [member.running for member in status.services] == [True, True]
    web, db = (f"terok-circuit-{project}.{service}" for service in ("web", "db"))

    # Tasks started later need no change to the rules.
    task1, task2 = (_start_task(project, number) for number in (1, 2))
    page = "import urllib.request as u; print(u.urlopen('http://web:8000', timeout=5).read())"
    assert "db:N" in _podman("exec", task1, "python", "-c", page).stdout
    assert not _reaches(task1, "db", 5432)
    assert not _reaches(task1, _address(task2), 7000)
    assert not _reaches(web, _address(task1), 7000)
    lookup = "import socket; socket.getaddrinfo('example.com', 80)"
    assert _podman("exec", web, "python", "-c", lookup, check=False).returncode != 0

    # Live changes.
    circuits.circuit_open(project, "tasks -> db:5432")
    assert _reaches(task1, "db", 5432)
    circuits.circuit_cut(project, "tasks -> db:5432")
    assert not _reaches(task1, "db", 5432)
    circuits.circuit_freeze(project)
    assert not _reaches(task1, "web", 8000)
    circuits.circuit_freeze(project, frozen=False)
    assert _reaches(task1, "web", 8000)

    # A second start changes nothing; a reset empties the database.
    started = _podman("inspect", db, "--format", "{{.Id}}").stdout
    circuits.circuit_up(project)
    assert _podman("inspect", db, "--format", "{{.Id}}").stdout == started
    _podman("exec", db, "touch", f"{DATA}/marker")
    circuits.circuit_reset(project)
    assert _podman("exec", db, "ls", f"{DATA}/marker", check=False).returncode != 0
    assert "db:N" in _podman("exec", task1, "python", "-c", page).stdout

    # It will not close under a running task.
    with pytest.raises(circuits.CircuitError, match="task1"):
        circuits.circuit_down(project)
    _podman("rm", "--force", "--time", "0", task1, task2)
    circuits.circuit_down(project)
    assert not circuits.circuit_status(project).up
    assert project not in _podman("ps", "--all", "--format", "{{.Names}}").stdout
    assert project not in _podman("network", "ls", "--format", "{{.Name}}").stdout
    assert project in _podman("volume", "ls", "--format", "{{.Name}}").stdout
    circuits.circuit_remove(project)
    assert project not in _podman("volume", "ls", "--format", "{{.Name}}").stdout


def test_a_service_that_dies_is_reported_with_its_log(
    project: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator sees why, instead of a timeout."""
    broken = RawCircuitSection(
        services={
            "db": {"image": PYTHON_IMAGE, "command": ["python", "-c", "raise OSError('no disk')"]}
        },
        inside=["tasks -> db:5432"],
    ).to_circuit()
    monkeypatch.setattr(
        circuits, "load_project", lambda name: SimpleNamespace(name=name, circuit=broken)
    )
    with pytest.raises(circuits.CircuitError, match="(?s)'db' stopped.*no disk"):
        circuits.circuit_up(project)
