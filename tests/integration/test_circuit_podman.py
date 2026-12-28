# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Run a web server and a Postgres server as a project circuit on real Podman.

Shielded containers launched the way the sandbox launches a task stand in for
tasks, so what is tested is the circuit: its addresses, rules, live changes,
volumes, and that Podman alone can run it.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from terok_util import SetupRequiredError, podman_userns_args

from terok.lib.core.circuit import CircuitState
from terok.lib.core.config import circuits_supported, make_sandbox_config
from terok.lib.core.yaml_schema import RawCircuitSection
from terok.lib.integrations.sandbox import Sandbox, ShieldManager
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
_CONNECT_AND_HOLD = """
import socket, sys
s = socket.create_connection((sys.argv[1], int(sys.argv[2])), 2)
print("open", flush=True); s.settimeout(20)
sys.stdin.readline()
s.sendall(bytes([0, 0, 0, 8, 4, 210, 22, 47])); print(s.recv(1), flush=True)
"""
WEB_PORT = 7000
_LISTEN = f"import http.server as h; h.test(h.SimpleHTTPRequestHandler, port={WEB_PORT})"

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
def make_project(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., str]]:
    """Builds projects from recipes, by default the web server and the database."""
    try:
        circuits._require_modern_podman()
    except circuits.CircuitError as exc:
        pytest.skip(str(exc))
    if not circuits_supported():
        pytest.skip("needs the patched terok-shield and terok-sandbox, see patches/circuits")
    monkeypatch.setenv("TEROK_STATE_DIR", str(tmp_path_factory.mktemp("state")))
    projects: dict[str, SimpleNamespace] = {}
    monkeypatch.setattr(circuits, "load_project", projects.__getitem__)

    def make(recipe: dict = RECIPE) -> str:
        name = f"itest-{uuid.uuid4().hex[:8]}"
        projects[name] = SimpleNamespace(
            name=name,
            circuit=RawCircuitSection(**recipe).to_circuit(),
            services_mode="socket",
            runtime="crun",
            clearance=False,
            aslr_control=False,
            hosts_file=None,
        )
        try:
            ShieldManager(tmp_path_factory.mktemp("probe"), make_sandbox_config()).pre_start(name)
        except SetupRequiredError as exc:
            pytest.skip(f"needs the shield's hooks: {exc}")
        return name

    try:
        yield make
    finally:
        for name in projects:
            _podman(
                "rm", "--force", "--ignore", "--time", "0", *(f"{name}-task{n}" for n in (1, 2))
            )
            circuits.circuit_remove(name)


@pytest.fixture
def start_task(tmp_path: Path) -> Callable[..., str]:
    """Starts a stand-in for task *number*, with the network flags a real one gets."""

    def start(project: str, number: int, *publish: str) -> str:
        made = circuits.load_project(project)
        name = f"{project}-task{number}"
        task_dir = tmp_path / name
        task_dir.mkdir()
        ports = tuple(int(flag.rpartition(":")[2]) for flag in publish)
        _podman(
            *("run", "--detach", "--name", name, *podman_userns_args()),
            *Sandbox(make_sandbox_config(made)).pre_start_args(name, task_dir, published=ports),
            *circuits.task_circuit_args(made),
            *(arg for flag in publish for arg in ("--publish", flag)),
            *(PYTHON_IMAGE, "python", "-c", _LISTEN),
        )
        return name

    return start


def _reaches(container: str, host: str, port: int) -> bool:
    argv = ("exec", container, "python", "-c", _CONNECT, host, str(port))
    return _podman(*argv, check=False).returncode == 0


def _page(container: str) -> str:
    page = "import urllib.request as u; print(u.urlopen('http://web:8000', timeout=5).read())"
    return _podman("exec", container, "python", "-c", page).stdout


def _address(container: str) -> str:
    networks = json.loads(_podman("inspect", container).stdout)[0]["NetworkSettings"]["Networks"]
    return next(iter(networks.values()))["IPAddress"]


def _gateway(project: str) -> str:
    state = CircuitState.load(project)
    assert state is not None
    return state.gateway


def _host_reaches(address: str, port: int) -> bool:
    """Whether the bridge's own address gets through, where newer Podman forwards from."""
    argv = ("unshare", "--rootless-netns", sys.executable, "-I", "-c", _CONNECT, address, str(port))
    return _podman(*argv, check=False).returncode == 0


def _free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as probe:
        return probe.getsockname()[1]


def _answers(port: int) -> bool:
    """Whether the host gets a page on *port*, allowing the server a moment to start."""
    for _attempt in range(20):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}", timeout=5) as page:
                return page.status == 200
        except OSError:
            time.sleep(0.25)
    return False


def test_web_server_and_postgres(
    make_project: Callable[..., str], start_task: Callable[..., str]
) -> None:
    """The whole life of a circuit, from its first start to its removal."""
    project = make_project()
    status = circuits.circuit_up(project)
    assert status.up
    assert [member.running for member in status.services] == [True, True]
    web, db = (f"terok-circuit-{project}.{service}" for service in ("web", "db"))
    assert len(_podman("ps", "--filter", f"name={project}", "--quiet").stdout.split()) == 2

    # Tasks started later need no change to the rules.
    task1, task2 = (start_task(project, number) for number in (1, 2))
    assert "db:N" in _page(task1)
    assert not _reaches(task1, "db", 5432)
    assert not _reaches(task1, _address(task2), WEB_PORT)
    assert not _reaches(web, _address(task1), WEB_PORT)
    lookup = "import socket; socket.getaddrinfo('example.com', 80)"
    assert _podman("exec", web, "python", "-c", lookup, check=False).returncode != 0
    assert not _reaches(web, _gateway(project), 53)

    # Live changes.
    circuits.circuit_open(project, "tasks -> db:5432")
    assert _reaches(task1, "db", 5432)
    circuits.circuit_cut(project, "tasks -> db:5432")
    assert not _reaches(task1, "db", 5432)
    circuits.circuit_open(project, f"web -> tasks:{WEB_PORT}")
    assert _reaches(web, _address(task1), WEB_PORT)
    assert not _reaches(task2, _address(task1), WEB_PORT)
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
    assert "db:N" in _page(task1)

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


def test_a_cut_ends_an_open_connection(
    make_project: Callable[..., str], start_task: Callable[..., str]
) -> None:
    """A connection made while the rule stood carries nothing afterwards."""
    project = make_project({**RECIPE, "inside": ["tasks -> db:5432"]})
    circuits.circuit_up(project)
    task = start_task(project, 1)
    for cut, answer in ((False, "b'N'"), (True, "")):
        held = subprocess.Popen(
            ["podman", "exec", "-i", task, "python", "-c", _CONNECT_AND_HOLD, "db", "5432"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert held.stdout is not None
        assert held.stdout.readline() == "open\n"
        if cut:
            circuits.circuit_cut(project, "tasks -> db:5432")
        said, _ = held.communicate("go\n", timeout=60)
        assert said.strip() == answer


def test_a_web_task_is_reached_through_its_published_port(
    make_project: Callable[..., str], start_task: Callable[..., str]
) -> None:
    """Two tasks use the same port in their containers; the host sees both, the circuit neither."""
    project = make_project()
    circuits.circuit_up(project)
    ports = [_free_port(), _free_port()]
    tasks = [
        start_task(project, number, f"127.0.0.1:{port}:{WEB_PORT}")
        for number, port in enumerate(ports, 1)
    ]
    assert all(map(_answers, ports))
    assert not _reaches(tasks[0], _address(tasks[1]), WEB_PORT)
    state = CircuitState.load(project)
    assert state is not None
    assert _host_reaches(_address(tasks[0]), WEB_PORT)
    assert not _host_reaches(state.addresses["web"], 8000)
    circuits.circuit_open(project, "tasks -> db:5432")
    circuits.circuit_freeze(project)
    assert all(map(_answers, ports))


def test_podman_alone_runs_it(
    make_project: Callable[..., str], start_task: Callable[..., str]
) -> None:
    """With everything stopped or gone, podman commands bring it back, rules included."""
    project = make_project()
    circuits.circuit_up(project)
    task = start_task(project, 1)
    services = [f"terok-circuit-{project}.{service}" for service in ("db", "web")]
    circuits.circuit_open(project, "tasks -> db:5432")
    circuits.circuit_cut(project, "tasks -> db:5432")

    _podman("stop", "--time", "2", task, *services)
    _podman("start", *services, task)
    assert circuits.circuit_status(project).up
    assert "db:N" in _page(task)
    assert not _reaches(task, "db", 5432)

    commands = circuits.circuit_commands(project)
    _podman("rm", "--force", "--time", "2", task, *services)
    _podman("network", "rm", f"terok-circuit-{project}")
    subprocess.run(["sh", "-e"], input="\n".join(commands), text=True, check=True)
    assert circuits.circuit_status(project).up
    task2 = start_task(project, 2)
    assert "db:N" in _page(task2)
    assert not _reaches(task2, "db", 5432)


def test_two_circuits_do_not_meet(
    make_project: Callable[..., str], start_task: Callable[..., str]
) -> None:
    """Neither a service nor a published port of one is reached from the other."""
    first, second = make_project(), make_project()
    for project in (first, second):
        circuits.circuit_up(project)
    here = start_task(first, 1)
    there = start_task(second, 1, f"127.0.0.1:{_free_port()}:{WEB_PORT}")
    state = CircuitState.load(second)
    assert state is not None
    assert "db:N" in _page(here)
    assert "db:N" in _page(there)
    assert not _reaches(here, state.addresses["web"], 8000)
    assert not _reaches(here, _address(there), WEB_PORT)


def test_a_service_that_dies_is_reported_with_its_log(make_project: Callable[..., str]) -> None:
    """The operator sees why, instead of a timeout."""
    broken = {
        "services": {
            "db": {"image": PYTHON_IMAGE, "command": ["python", "-c", "raise OSError('no disk')"]}
        },
        "inside": ["tasks -> db:5432"],
    }
    with pytest.raises(circuits.CircuitError, match="(?s)'db' stopped.*no disk"):
        circuits.circuit_up(make_project(broken))
