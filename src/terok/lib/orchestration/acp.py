# SPDX-FileCopyrightText: 2027 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Resolve existing task identity and shared storage for direct Kit ACP attach.

Image metadata supplies the complete adapter command. Task metadata only names
the operator-approved editor workspace; actual live mounts must confirm it.
No project-tag lookup, model probe, or task lifecycle mutation is performed.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, BinaryIO

from ..core.config import make_sandbox_config
from ..core.projects import load_project
from ..core.runtime import resolve_runtime
from ..integrations.executor import (
    KIT_LABEL,
    AcpPathBinding,
    AcpPathMap,
    acp_from_labels,
    connect_acp,
)
from ..integrations.sandbox import PodmanRuntime, Sandbox
from .tasks import container_name, load_task_meta

if TYPE_CHECKING:
    from ..integrations.executor import AcpEndpoint
    from ..integrations.sandbox import ContainerInspection


def kit_task_acp_endpoints(
    project_name: str, task_id: str, mode: str | None
) -> dict[str, AcpEndpoint] | None:
    """List declarations from a task's actual image, or ``None`` for native tasks."""
    if mode is None:
        return None
    snapshot = PodmanRuntime().container(container_name(project_name, mode, task_id)).inspect()
    return _kit_endpoints(snapshot)


def connect_task_acp(
    project_name: str,
    task_id: str,
    *,
    agent: str | None = None,
    guest_only: bool = False,
    stdin: BinaryIO,
    stdout: BinaryIO,
    stderr: BinaryIO,
) -> int | None:
    """Attach to one declared Kit adapter; leave native tasks to their existing bridge.

    A shared workspace must be an explicit launch binding confirmed by live
    container inspection. A sealed or independent checkout requires the
    caller's explicit ``guest_only`` acknowledgement instead of a guessed map.
    """
    metadata, _ = load_task_meta(project_name, task_id)
    mode = metadata.get("mode")
    if mode is None:
        return None
    name = container_name(project_name, mode, task_id)
    snapshot = PodmanRuntime().container(name).inspect()
    endpoints = _kit_endpoints(snapshot)
    if endpoints is None:
        return None
    if not endpoints:
        raise ValueError("This Kit task declares no ACP endpoint")
    if agent is None:
        if len(endpoints) != 1:
            raise ValueError(f"Select an ACP endpoint with --agent: {', '.join(sorted(endpoints))}")
        agent = next(iter(endpoints))
    if agent not in endpoints:
        raise ValueError(
            f"Unknown ACP endpoint {agent!r}; available: {', '.join(sorted(endpoints))}"
        )
    assert snapshot is not None  # An endpoint requires a successfully inspected image.
    bindings = metadata.get("launch_bindings") or {}
    cwd = bindings.get("workspace_container_path")
    if not isinstance(cwd, str):
        raise ValueError("Kit task has no recorded guest workspace; recreate the task")
    paths = _workspace_paths(bindings, snapshot.mounts, guest_only=guest_only)
    project = load_project(project_name)
    sandbox = Sandbox(make_sandbox_config(project), runtime=resolve_runtime(project))
    return connect_acp(
        sandbox,
        name,
        endpoints[agent],
        cwd=cwd,
        paths=paths,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
    )


def _kit_endpoints(snapshot: ContainerInspection | None) -> dict[str, AcpEndpoint] | None:
    """Use immutable originating-image metadata, never a descriptor in the guest."""
    if snapshot is None or snapshot.image is None:
        return None
    labels = snapshot.image.labels()
    return acp_from_labels(labels) if KIT_LABEL in labels else None


def _workspace_paths(
    bindings: dict[str, Any],
    mounts: tuple[tuple[str, str], ...],
    *,
    guest_only: bool,
) -> AcpPathMap:
    """Expose only a confirmed explicit workspace, retaining every mount shadow."""
    workspace = bindings.get("workspace")
    destination = bindings.get("workspace_container_path")
    root = Path(workspace).resolve() if workspace else None
    paths = tuple(
        AcpPathBinding(
            Path(source),
            PurePosixPath(target),
            expose_to_editor=root is not None
            and Path(source).resolve() == root
            and target == destination,
        )
        for source, target in mounts
    )
    return AcpPathMap(paths, guest_only=guest_only)
