# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Exercise authoritative approvals through the real subscriber and Textual bridge."""

import asyncio
import socket
from unittest import mock

import pytest
from terok_clearance import ClearanceEvent, DecisionOutcome, EventSubscriber
from terok_clearance.wire.approvals import ShieldApproval, ShieldApprovalSnapshot

from tests.testnet import EGRESS_DOMAIN, HTTPS_PORT, TEST_IP

_CONTAINER = "aabbccddeeff"
_REQUEST = f"{_CONTAINER}:1"
_EPOCH = "first-hub"
_NEXT_EPOCH = "replacement-hub"
_WAIT_SECONDS = 5


@pytest.mark.asyncio
async def test_snapshot_delivery_preserves_uncertainty_and_revokes_actions() -> None:
    """One lost reply stays visible while stale actions and confirmed rows retire."""
    from textual.widgets import ListView

    from terok.tui.clearance_screen import ClearanceApp

    entered, release = asyncio.Event(), asyncio.Event()

    async def lose_reply(*_args: object) -> DecisionOutcome:
        """Hold the dispatch so repeated keypresses exercise the claimed state."""
        entered.set()
        await release.wait()
        return DecisionOutcome(False, "Reply lost; inspect shield state")

    client = mock.Mock(decide=mock.AsyncMock(side_effect=lose_reply), stop=mock.AsyncMock())
    discovery = mock.Mock(start=mock.AsyncMock(), stop=mock.AsyncMock())
    event = ClearanceEvent(
        type="connection_blocked",
        container=_CONTAINER,
        request_id=_REQUEST,
        dest=TEST_IP,
        domain=EGRESS_DOMAIN,
        port=HTTPS_PORT,
        proto=socket.IPPROTO_TCP,
    )

    def snapshot(state: str = "pending", epoch: str = _EPOCH) -> ShieldApprovalSnapshot:
        """Keep the observation immutable while the authoritative outcome advances."""
        action = "" if state == "pending" else "allow"
        return ShieldApprovalSnapshot(
            epoch, [ShieldApproval(event, 1, state, action, "")], True, ""
        )

    with mock.patch("terok.lib.api.clearance.MultiSocketSubscriber", return_value=discovery):
        async with ClearanceApp().run_test() as pilot:
            screen = pilot.app.screen
            subscriber = EventSubscriber(screen._notifier, client=client)
            pending = screen.query_one("#pending-list", ListView)

            async def feed(view: ShieldApprovalSnapshot | None) -> None:
                """Admit authority, then let its asynchronous notification reach Textual."""
                await subscriber._on_approvals(view)
                await pilot.pause()

            try:
                await feed(snapshot())
                assert len(pending) == 1
                screen.action_allow_selected()
                screen.action_allow_selected()
                async with asyncio.timeout(_WAIT_SECONDS):
                    await entered.wait()
                client.decide.assert_awaited_once_with(_EPOCH, _REQUEST, 1, "allow")
                release.set()
                await pilot.pause()
                assert [row.state for row in screen._pending.values()] == ["unknown"]
                assert "Unknown (1)" in pending.border_title

                await subscriber._on_event(
                    ClearanceEvent(type="container_exited", container=_CONTAINER)
                )
                await feed(snapshot(epoch=_NEXT_EPOCH))
                assert sorted(row.state for row in screen._pending.values()) == [
                    "pending",
                    "unknown",
                ]
                assert len(pending) == 2

                await feed(None)
                assert all(not row.actions for row in screen._pending.values())
                for index in range(len(pending)):
                    pending.index = index
                    screen.action_allow_selected()
                    screen.action_deny_selected()
                assert client.decide.await_count == 1

                # The replacement authority can confirm its own request, but cannot
                # settle the old hub's lost reply merely by omitting that binding.
                await feed(snapshot("applied", epoch=_NEXT_EPOCH))
                assert [row.state for row in screen._pending.values()] == ["unknown"]
                assert len(pending) == 1
            finally:
                release.set()
                await subscriber.stop()
            await pilot.pause()
            assert not screen._pending
            assert len(pending) == 0
            assert pending.border_title == "Pending (0)"
