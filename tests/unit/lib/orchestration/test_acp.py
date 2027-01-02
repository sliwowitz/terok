# SPDX-FileCopyrightText: 2027 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Kit ACP attaches to the actual task image and verified live workspace only."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from terok.lib.orchestration import acp

GUEST_ROOT = "/workspace"
NESTED_ROOT = "/workspace/cache"


@pytest.fixture
def task(monkeypatch, tmp_path):
    """A task with an immutable Kit image and an explicit live host workspace."""
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    labels = {
        acp.KIT_LABEL: json.dumps(
            {
                "acp": {
                    "agent-a": {
                        "command": ["adapter-a"],
                        "env": {"MODE": "full"},
                        "protocolVersion": 1,
                    }
                }
            }
        )
    }
    snapshot = SimpleNamespace(
        image=SimpleNamespace(labels=lambda: labels),
        mounts=((str(workspace), GUEST_ROOT), (str(tmp_path / "cache"), NESTED_ROOT)),
        state="running",
    )
    runtime = Mock()
    runtime.container.return_value.inspect.return_value = snapshot
    monkeypatch.setattr(acp, "PodmanRuntime", lambda: runtime)
    metadata = {
        "mode": "cli",
        "launch_bindings": {"workspace": str(workspace), "workspace_container_path": GUEST_ROOT},
    }
    monkeypatch.setattr(acp, "load_task_meta", lambda *a: (metadata, tmp_path / "meta"))
    project = object()
    monkeypatch.setattr(acp, "load_project", lambda name: project)
    monkeypatch.setattr(acp, "make_sandbox_config", lambda p: None)
    monkeypatch.setattr(acp, "resolve_runtime", lambda p: runtime)
    monkeypatch.setattr(acp, "Sandbox", lambda *a, **kw: SimpleNamespace(runtime=runtime))
    connect = Mock(return_value=23)
    monkeypatch.setattr(acp, "connect_acp", connect)
    return SimpleNamespace(
        metadata=metadata,
        snapshot=snapshot,
        labels=labels,
        connect=connect,
        runtime=runtime,
        workspace=workspace,
    )


def _connect(**kwargs):
    """Connect without any real terminal or container transport."""
    return acp.connect_task_acp(
        "project", "task", stdin=io.BytesIO(), stdout=io.BytesIO(), stderr=io.BytesIO(), **kwargs
    )


def test_attach_uses_actual_image_and_only_verified_shared_workspace(task):
    """A new project image tag cannot change the already-running task's adapter."""
    assert _connect() == 23
    args, kwargs = task.connect.call_args
    assert args[1] == "project-cli-task"
    assert args[2].command == ("adapter-a",)
    assert args[2].env == {"MODE": "full"}
    assert kwargs["cwd"] == GUEST_ROOT
    paths = kwargs["paths"]
    assert paths.to_guest(str(task.workspace / "src")) == f"{GUEST_ROOT}/src"
    assert paths.to_host(f"{NESTED_ROOT}/file") is None
    assert task.runtime.container.call_count == 1


def test_live_mount_mismatch_does_not_infer_host_visibility(task):
    """Sealed/copy storage or a replaced bind cannot masquerade as shared storage."""
    task.snapshot.mounts = ()
    _connect()
    assert not task.connect.call_args.kwargs["paths"].bindings


def test_guest_only_keeps_independent_paths(task):
    """Explicit guest mode needs no fabricated host checkout mapping."""
    task.metadata["launch_bindings"]["workspace"] = None
    assert _connect(guest_only=True) == 23
    paths = task.connect.call_args.kwargs["paths"]
    assert paths.to_guest(GUEST_ROOT) == GUEST_ROOT
    assert not any(binding.expose_to_editor for binding in paths.bindings)


def test_ambiguous_endpoint_requires_explicit_selection(task):
    """Agent selection is not synthesized into ACP's model namespace."""
    metadata = json.loads(task.labels[acp.KIT_LABEL])
    metadata["acp"]["agent-b"] = {"command": ["adapter-b"]}
    task.labels[acp.KIT_LABEL] = json.dumps(metadata)
    with pytest.raises(ValueError, match="--agent.*agent-a, agent-b"):
        _connect()
    assert _connect(agent="agent-b") == 23
    assert task.connect.call_args.args[2].command == ("adapter-b",)
    with pytest.raises(ValueError, match="Unknown ACP endpoint"):
        _connect(agent="missing")


def test_discovery_reads_declarations_without_exec_or_model_probe(task):
    """Discovery includes endpoints whether or not a host vault can be unlocked."""
    endpoints = acp.kit_task_acp_endpoints("project", "task", "cli")
    assert list(endpoints) == ["agent-a"]
    task.runtime.exec.assert_not_called()
    task.connect.assert_not_called()


def test_native_image_retains_legacy_path(task):
    """No Kit marker means no direct-path ownership of the task."""
    task.labels.clear()
    assert _connect() is None
    assert acp.kit_task_acp_endpoints("project", "task", "cli") is None
    task.connect.assert_not_called()


def test_no_endpoint_is_not_native_fallback(task):
    """A Kit with no ACP declaration must not trigger legacy wrapper probing."""
    task.labels[acp.KIT_LABEL] = json.dumps({"acp": {}})
    with pytest.raises(ValueError, match="no ACP"):
        _connect()
    task.connect.assert_not_called()


def test_missing_recorded_workspace_is_actionable(task):
    """Do not silently guess the namespace for old/incomplete task metadata."""
    task.metadata.pop("launch_bindings")
    with pytest.raises(ValueError, match="recorded guest workspace"):
        _connect(guest_only=True)


def test_unstarted_task_keeps_legacy_error_path(task):
    """An unstarted task cannot have a direct endpoint or trigger exec."""
    task.metadata["mode"] = None
    assert _connect() is None
    assert acp.kit_task_acp_endpoints("project", "task", None) is None
    task.runtime.container.assert_not_called()
