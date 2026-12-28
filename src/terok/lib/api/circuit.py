# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Project circuits — public API surface.

A circuit is a project's own network of service containers, which the
project's tasks join.  Every verb takes the project's name, raises
``CircuitError`` with a message for the operator, and blocks while Podman
works — call them from a worker thread.  ``ValueError`` means a rule that
could not be read or names nobody on the circuit.
"""

from terok.lib.orchestration.circuits import (
    CircuitError,
    CircuitStatus,
    MemberStatus,
    circuit_commands,
    circuit_cut,
    circuit_down,
    circuit_freeze,
    circuit_open,
    circuit_reset,
    circuit_status,
    circuit_up,
)

__all__ = [
    "CircuitError",
    "CircuitStatus",
    "MemberStatus",
    "circuit_commands",
    "circuit_cut",
    "circuit_down",
    "circuit_freeze",
    "circuit_open",
    "circuit_reset",
    "circuit_status",
    "circuit_up",
]
